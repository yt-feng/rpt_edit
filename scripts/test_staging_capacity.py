"""Synthetic tests. No cloud calls or private inputs."""
import contextlib
import io
import json
import unittest
from unittest.mock import patch

import staging_capacity as check


def config():
    return dict(root="/fixture", suffix=".dat", low=6, high=9, keep=1,
                checkpoint=dict(through="2001-01-02T00:00:00Z", bytes=5))


def row(name, size=None, day=1):
    item = {"path_lower": "/fixture/" + name, ".tag": "folder"}
    if size is not None:
        item.update({".tag": "file", "size": size,
                     "server_modified": f"2001-01-{day:02}T00:00:00Z"})
    return item


class ValidatorTests(unittest.TestCase):
    def test_inclusive_cutoff_and_limit(self):
        data = [row("010101"), row("010101/a.dat", 5, 2), row("010103"),
                row("010103/sub/b.dat", 4, 3)]
        self.assertEqual(check.assess(config(), data), dict(
            checkpoint="match", capacity="reached", coverage="complete", protected="clear"))
        self.assertEqual(check.assess(config(), data[:-1])["coverage"], "incomplete")

    def test_age_and_folder_order_differ(self):
        data = [row("010103"), row("010103/a.dat", 1), row("other", 8, 3)]
        self.assertEqual(check.assess(config(), data)["protected"], "overlap")
        self.assertEqual(check.assess(config(), data)["checkpoint"], "different")

    def test_calendar_and_suffix(self):
        for group, leaf in [("010132", "x.dat"), ("20010102", "x.bin")]:
            data = [row(group), row(group + "/" + leaf, 2)]
            self.assertEqual(check.assess(config(), data)["coverage"], "incomplete")

    def test_repeat_and_out_of_root_rejected(self):
        entry = row("a.dat", 5)
        with self.assertRaises(ValueError):
            check.assess(config(), [entry, entry])
        with self.assertRaises(ValueError):
            check.assess(config(), [{"path_lower": "/other/item"}])

    def test_invalid_policy(self):
        for change in [dict(low=9), dict(keep=False), dict(root="/"), dict(suffix="")]:
            with self.assertRaises(ValueError):
                check.policy(json.dumps({**config(), **change}))

    @patch.dict(check.os.environ, {"DROPBOX_APP_KEY": "a", "DROPBOX_APP_SECRET": "b",
                                  "DROPBOX_REFRESH_TOKEN": "c"})
    def test_metadata_only_and_pagination(self):
        replies = [{"access_token": "test"}, {"entries": [row("010101")],
                   "has_more": True, "cursor": "c"}, {"entries": [], "has_more": False},
                   {"entries": [row("010101")], "has_more": False}]
        with patch.object(check, "post", side_effect=replies) as call:
            self.assertEqual(list(check.metadata("/fixture", check.access_token())), [row("010101")])
            self.assertEqual(call.call_args_list[0].args[1]["scope"], "files.metadata.read")
            self.assertTrue(call.call_args_list[1].args[0].endswith("/files/list_folder"))
            self.assertTrue(call.call_args_list[2].args[0].endswith("/list_folder/continue"))

            self.assertFalse(call.call_args_list[1].args[1]["recursive"])
            self.assertTrue(call.call_args_list[3].args[1]["recursive"])

    def test_scan_all_groups(self):
        data = [dict(entries=[row("010101"), row("side"), row("x", 1)], has_more=False),
                dict(entries=[row("010101"), row("010101/child", 2)], has_more=False),
                dict(entries=[row("side/d", 3), dict(row("side/z", 4), is_downloadable=False)], has_more=False)]
        with patch.object(check, "post", side_effect=data):
            result = check.metadata("/fixture", "test")
            self.assertEqual(sum(x.get("size", 0) for x in result), 6)
            self.assertEqual(len(result), 5)

    def test_metadata_retry(self):
        refusal = check.HTTPError("", 403, "sensitive", {}, None)
        data = [refusal, dict(entries=[row("a", 3)], has_more=False)]
        with patch.object(check, "post", side_effect=data), patch.object(check, "access_token", return_value="b"):
            self.assertEqual(check.metadata("/fixture", "a"), [row("a", 3)])
        self.assertEqual(check.error_kind(refusal), "http-403")

    def test_paginated_updates(self):
        data = [dict(entries=[row("a", 1), row("b", 2)], has_more=True, cursor="a"),
                dict(entries=[row("a", 3), dict(row("b"), **{".tag": "deleted"})], has_more=False)]
        with patch.object(check, "post", side_effect=data):
            self.assertEqual(list(check.metadata("/fixture", "test")), [row("a", 3)])

    def test_output_is_fixed_even_on_error(self):
        output = io.StringIO()
        with patch.dict(check.os.environ, {"STAGING_CAPACITY_POLICY": json.dumps(config())}), \
                patch.object(check, "access_token", side_effect=RuntimeError("sensitive")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(check.main(), 1)
        self.assertEqual(output.getvalue(), "status=authorization-unavailable\n")


if __name__ == "__main__":
    unittest.main()
