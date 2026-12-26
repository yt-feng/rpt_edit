import json
import unittest
from types import SimpleNamespace
from unittest.mock import Mock
from portal_notify_recent import LATEST_PAGE, LATEST_OUTPUT, LATEST_RECEIPT, PAGE, OUTPUT, RECEIPT, SITE_BUILD_KEY, notify

KEY = "a" * 32
ORIGIN = "https://example.invalid"
ROW = {"id": "hot:1234567890123456", "path": "/reports/" + "a" * 24 + ".html"}


class NotifyTest(unittest.TestCase):
    def setUp(self):
        self.data = {OUTPUT: {"version": 1, "items": [ROW]}}
        self.storage = Mock(bucket="private")
        self.storage.read.side_effect = self.data.get
        self.storage.client.put_object.side_effect = lambda **kw: self.data.update({kw["Key"]: json.loads(kw["Body"])})
        self.site = Mock(origin=ORIGIN)
        self.page = SimpleNamespace(status_code=200, headers={"x-recent-guides": "v1"}, content=(
            '<link rel="canonical" href="' + ORIGIN + PAGE + '"><body data-recent-count="1" data-recent-guides="v1">'
            '<main><a data-guide="' + ROW["id"] + '" href="' + ROW["path"] + '">Reading</a></main>').encode())
        self.site.get.side_effect = lambda path: self.page if path == PAGE else SimpleNamespace(status_code=200, content=KEY.encode())
        self.site.site.post.return_value.status_code = 202

    def test_heartbeat_and_receipt(self):
        self.assertEqual(notify(self.storage, self.site, KEY), "acknowledged_202")
        self.assertNotIn(KEY, str(self.data[RECEIPT]))
        self.assertEqual(self.site.site.post.call_args.kwargs["json"]["urlList"], [ORIGIN + PAGE])
        self.data[OUTPUT]["generated_at"] = "later"
        self.assertEqual(notify(self.storage, self.site, KEY), "unchanged")
        self.site.site.post.assert_called_once()
        self.page.content = self.page.content.replace(b"Reading", b"Updated")
        self.assertEqual(notify(self.storage, self.site, KEY), "acknowledged_202")

    def test_hidden_inconsistent_and_empty_not_submitted(self):
        self.page.headers["x-robots-tag"] = "noindex,follow"
        self.assertEqual(notify(self.storage, self.site, KEY), "awaiting_visibility")
        self.page.headers.pop("x-robots-tag")
        self.page.content = self.page.content.replace(b"hot:", b"bad:")
        self.assertEqual(notify(self.storage, self.site, KEY), "awaiting_visibility")
        self.data[OUTPUT]["items"] = []
        self.assertEqual(notify(self.storage, self.site, KEY), "empty")
        self.site.site.post.assert_not_called()

    def test_public_proof_tracks_the_serving_slot(self):
        def get(path):
            if path == PAGE:
                return self.page
            if path == "/" + SITE_BUILD_KEY + ".txt":
                return SimpleNamespace(status_code=200, content=(SITE_BUILD_KEY + "\n").encode())
            return SimpleNamespace(status_code=404, content=b"")
        self.site.get.side_effect = get
        self.assertEqual(notify(self.storage, self.site, KEY), "acknowledged_202")
        payload = self.site.site.post.call_args.kwargs["json"]
        self.assertEqual(payload["key"], SITE_BUILD_KEY)
        self.assertEqual(payload["keyLocation"], ORIGIN + "/" + SITE_BUILD_KEY + ".txt")

    def test_no_public_proof_never_submits(self):
        self.site.get.side_effect = lambda path: self.page if path == PAGE else SimpleNamespace(status_code=200, content=b"unknown")
        with self.assertRaises(ValueError):
            notify(self.storage, self.site, KEY)
        self.site.site.post.assert_not_called()

    def test_latest_canonical_additions_are_verified_and_never_repeat_on_reordering(self):
        row = {"id": "a" * 24, "path": ROW["path"]}
        self.data[LATEST_OUTPUT] = {"version": 1, "items": [row]}
        self.page.headers = {"x-latest-reports": "v1"}
        self.page.content = (self.page.content.replace(PAGE.encode(), LATEST_PAGE.encode())
                             .replace(b"recent-guides", b"latest-reports").replace(b"recent-count", b"latest-count")
                             .replace(b"data-guide", b"data-report").replace(ROW["id"].encode(), row["id"].encode()))
        self.site.get.side_effect = lambda path: self.page if path == LATEST_PAGE else SimpleNamespace(status_code=200, content=KEY.encode())
        self.site.live.return_value = False
        with self.assertRaises(ValueError):
            notify(self.storage, self.site, KEY, latest=True)
        self.site.site.post.assert_not_called()
        self.site.live.return_value = True
        self.assertEqual(notify(self.storage, self.site, KEY, latest=True), "acknowledged_202")
        self.assertEqual(self.site.site.post.call_args.kwargs["json"]["urlList"], [ORIGIN+LATEST_PAGE, ORIGIN+ROW["path"]])
        self.assertIn(LATEST_RECEIPT, self.data)
        self.assertNotIn(RECEIPT, self.data)
        self.page.content = self.page.content.replace(b"Reading", b"Revision")
        notify(self.storage, self.site, KEY, latest=True)
        self.assertEqual(self.site.site.post.call_args.kwargs["json"]["urlList"], [ORIGIN+LATEST_PAGE])
        self.assertEqual(notify(self.storage, self.site, KEY, latest=True), "unchanged")

    def test_unacknowledged_is_retried(self):
        self.site.site.post.return_value.status_code = 429
        with self.assertRaises(RuntimeError):
            notify(self.storage, self.site, KEY)
        self.assertNotIn(RECEIPT, self.data)


if __name__ == "__main__":
    unittest.main()
