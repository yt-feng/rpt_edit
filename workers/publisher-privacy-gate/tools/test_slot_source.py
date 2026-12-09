import hashlib
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock

from slot_source import SlotSource, static_tree_sha256

class Client:
    def __init__(self):
        self.objects = {}
    def get_object(self, Bucket, Key):
        body = self.objects[Key]
        return {'Body': io.BytesIO(body), 'ContentLength':len(body)}

class SourceTests(unittest.TestCase):
    def setUp(self):
        self.client=Client()
        self.data=b'{"items":[{"id":"original-slot-version"}]}'
        self.hub=b'<html>old site metadata</html>'
        self.rows={'data/catalog.json':self.data, 'reports/institutions/example/index.html':self.hub}
        files={}
        for k,v in self.rows.items():
            self.client.objects['edge-static/slots/b/'+k]=v
            files[k]={'size':len(v),'sha256':hashlib.sha256(v).hexdigest()}
        state={'schema_version':1,'slot':'b','release_id':'2'*32,'tree_sha256':static_tree_sha256(files)}
        self.get_state=Mock(return_value=state)
        self.client.objects['edge-static/slot-manifests/b.json']=json.dumps({**state,'file_count':len(files),'files':files}).encode()
        self.source=SlotSource(self.client,'bucket',self.get_state)
    def test_ignores_public_overlay_and_handles_hub(self):
        self.assertEqual(self.source('/data/catalog.json'),self.data)
        self.assertEqual(self.source('/reports/institutions/example/',optional=True),self.hub)
        self.assertIsNone(self.source('/reports/no-such.html',optional=True))
        with tempfile.TemporaryDirectory() as d:
            target=Path(d)/'full.json'
            self.source.to_file('data/catalog.json',target)
            self.assertEqual(target.read_bytes(),self.data)
    def test_file_and_identity_verified(self):
        self.client.objects['edge-static/slots/b/data/catalog.json']=b'x'*len(self.data)
        with self.assertRaises(ValueError): self.source('/data/catalog.json')
        with self.assertRaises(ValueError): self.source('/data/../../private')
        self.get_state.return_value={**self.get_state.return_value,'release_id':'3'*32}
        with self.assertRaises(ValueError): SlotSource(self.client,'bucket',self.get_state)
        self.assertEqual(json.loads(self.source('/.well-known/edge-state'))['release_id'],'3'*32)

if __name__=='__main__':
    unittest.main()
