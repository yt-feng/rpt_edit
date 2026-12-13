from datetime import datetime
from hashlib import sha256
import io
import json
import unittest
from unittest.mock import Mock
from types import SimpleNamespace

if __package__:
    from .macronotes_publish import BJ, PREFIX, Store, stage
else:
    from macronotes_publish import BJ, PREFIX, Store, stage


def morning(day=13, hour=7):
    return datetime(2026, 12, day, hour, 25, tzinfo=BJ)


def edition(day, key):
    mp3 = b'ID3' + day.isoformat().encode()
    return dict(source_key=key or sha256(mp3).hexdigest()[:24], title='口径与数据',
                duration=135, size=len(mp3), notes='本期使用 AI 合成语音。',
                sha256=sha256(mp3).hexdigest()), mp3


class Client:
    exceptions = SimpleNamespace(NoSuchKey=KeyError)

    def __init__(self):
        self.data = {}
        self.writes = []
        self.error = None

    def get_object(self, Bucket, Key):
        body, meta, tag = self.data[Key]
        return dict(Body=io.BytesIO(body), Metadata=meta, ETag=tag, ContentLength=len(body))

    def put_object(self, Bucket, Key, Body, Metadata, ContentType, **cond):
        if Key == self.error:
            raise RuntimeError('Interrupted')
        expected = dict(IfMatch=self.data[Key][2]) if Key in self.data else dict(IfNoneMatch='*')
        if cond != expected:
            raise ValueError('Concurrent write')
        self.writes.append(Key)
        self.data[Key] = (Body, Metadata, sha256(Body).hexdigest())


class StageTests(unittest.TestCase):
    def setUp(self):
        self.client = Client()
        self.store = Store(self.client, 'test')
        self.fetch = Mock(side_effect=edition)

    def test_first_and_replay(self):
        stage(self.store, self.fetch, morning())
        stage(self.store, self.fetch, morning(13, 21))
        self.fetch.assert_called_once_with(morning().date(), 'a8918547fe6d864ed06bf001')
        self.assertEqual(len(self.client.writes), 4)
        audio, _, catalog, feed = self.client.writes
        self.assertEqual(feed, PREFIX + 'feed.xml')
        row, = json.loads(self.client.data[catalog][0])
        self.assertEqual(row['day'], '20261214')
        self.assertEqual(self.client.data[audio][1]['release'], str(row['release']))
        self.assertIn(b'Mon, 14 Dec 2026 00:30:00 GMT', self.client.data[feed][0])

    def test_repair_interrupted_write(self):
        self.client.error = PREFIX + 'feed.xml'
        with self.assertRaisesRegex(RuntimeError, 'Interrupted'):
            stage(self.store, self.fetch, morning())
        self.client.error = None
        stage(self.store, self.fetch, morning(), 'show@example.org', refresh_only=True)
        self.assertIn(b'show@example.org', self.store.get('feed.xml')[0])
        self.assertEqual(self.fetch.call_count, 1)
        self.assertEqual(len(self.client.writes), 4)

    def test_before_and_after_cutoff(self):
        stage(self.store, self.fetch, morning(14))
        self.assertEqual(self.fetch.call_count, 2)
        stage(self.store, self.fetch, morning(16, 9))
        days = [x['day'] for x in json.loads(self.store.get('catalog.json')[0])]
        self.assertEqual(days, ['20261214', '20261215', '20261217'])

    def test_invalid_audio_does_not_change_feed(self):
        stage(self.store, self.fetch, morning())
        bad = lambda d, k: (edition(d, k)[0], b'bad')
        with self.assertRaises(ValueError):
            stage(self.store, bad, morning(14))
        self.assertEqual(len(self.client.writes), 4)
        del self.client.data[PREFIX + 'catalog.json']
        with self.assertRaisesRegex(RuntimeError, 'Missing catalog'):
            stage(self.store, self.fetch, morning(14))
        self.assertEqual(len(self.client.writes), 4)


if __name__ == '__main__':
    unittest.main()
