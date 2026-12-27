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

    def test_binding_needs_both_independent_pins_and_exact_root(self):
        pinned = dict(config(), account_id="acct", folder_id="folder")
        auth = dict(access_token="opaque", account_id="acct", scope="files.metadata.read")
        live = {".tag": "folder", "path_lower": "/fixture", "id": "folder"}
        with patch.object(check, "authorization", return_value=auth) as renewal, \
                patch.object(check, "post", return_value=live) as read:
            self.assertEqual(check.binding_status(config()),
                             dict(capability="absent", binding="unpinned"))
            self.assertEqual(check.binding_status(pinned)["binding"], "match")
            self.assertEqual(check.binding_status(dict(pinned, folder_id="x"))["binding"], "different")
            self.assertEqual(check.binding_status(dict(pinned, account_id="x"))["binding"], "different")
            live["path_lower"] = "/different"
            self.assertEqual(check.binding_status(pinned)["binding"], "different")
            self.assertTrue(all(call.args[0].endswith("/files/get_metadata") for call in read.call_args_list))
            self.assertEqual(renewal.call_args.kwargs, {"reduced": False})

    def test_no_capability_or_identity_inferred_from_missing_fields(self):
        pinned = dict(config(), account_id="acct", folder_id="folder")
        live = {".tag": "folder", "path_lower": "/fixture", "id": "folder"}
        with patch.object(check, "authorization", return_value=dict(access_token="opaque")), \
                patch.object(check, "post", return_value=live):
            self.assertEqual(check.binding_status(pinned),
                             dict(capability="unknown", binding="unverified"))

    def test_metadata_failure_does_not_expose_grant_or_error_text(self):
        grant = dict(access_token="opaque", scope="files.content.write files.metadata.read")
        with patch.object(check, "authorization", return_value=grant), \
                patch.object(check, "post", side_effect=check.URLError("sensitive")):
            self.assertEqual(check.binding_status(config()),
                             dict(capability="present", binding="unverified"))

    def test_scheduled_scan_does_not_acquire_an_extra_grant(self):
        with patch.dict(check.os.environ, {"STAGING_CAPACITY_POLICY": json.dumps(config()),
                                         "GITHUB_EVENT_NAME": "workflow_run"}), \
                patch.object(check, "access_token", return_value="sample"), \
                patch.object(check, "metadata", return_value=[]), \
                patch.object(check, "binding_status") as audit, contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(check.main(), 0)
            audit.assert_not_called()

    @patch.dict(check.os.environ, {"DROPBOX_REFRESH_TOKEN": "synthetic"})
    def test_manual_subset_probe_uses_only_the_token_route(self):
        for scope, outcome in (("", "unspecified"), ("files.metadata.read", "absent"),
                               ("files.content.write files.metadata.read", "present")):
            with patch.object(check, "post", return_value=dict(access_token="discard", scope=scope)) as call:
                self.assertEqual(check.capability_status({}), outcome)
                self.assertEqual(call.call_count, 1)
                self.assertTrue(call.call_args.args[0].endswith("/oauth2/token"))
                self.assertEqual(call.call_args.args[1]["scope"], "files.metadata.read files.content.write")
        with patch.object(check, "post", side_effect=check.URLError("opaque")):
            self.assertEqual(check.capability_status({}), "unconfirmed")

    def test_exact_receipt_and_no_identity_output(self):
        salt = "a" * 64
        message = json.dumps(["binding-v1", salt, "one", "two"], separators=(",", ":")).encode()
        receipt = dict(schema=1, salt=salt, identity=check.hashlib.sha256(message).hexdigest())
        folder = {".tag": "folder", "path_lower": "/fixture", "id": "two"}
        auth = dict(access_token="opaque", scope="files.metadata.read")
        with patch.object(check, "authorization", return_value=auth), \
                patch.object(check, "post", side_effect=[folder, {"account_id": "one"}]) as reads:
            self.assertEqual(check.binding_status(dict(config(), binding_receipt=receipt)),
                             dict(binding="match", capability="absent"))
            self.assertTrue(reads.call_args.args[0].endswith("/users/get_current_account"))
        self.assertEqual(check.compare_receipt(receipt, {"account_id": "other"}, folder), "different")
        self.assertEqual(check.compare_receipt({}, auth, folder), "unverified")

    def test_output_is_fixed_even_on_error(self):
        output = io.StringIO()
        with patch.dict(check.os.environ, {"STAGING_CAPACITY_POLICY": json.dumps(config())}), \
                patch.object(check, "access_token", side_effect=RuntimeError("sensitive")), \
                contextlib.redirect_stdout(output):
            self.assertEqual(check.main(), 1)
        self.assertEqual(output.getvalue(), "status=authorization-unavailable\n")


if __name__ == "__main__":
    unittest.main()
