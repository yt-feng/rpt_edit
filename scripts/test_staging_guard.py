"""Synthetic event, revision, privacy and postcondition tests. No network."""

from contextlib import redirect_stdout
from copy import deepcopy
from io import BytesIO, StringIO
import json
from unittest import TestCase, main
from unittest.mock import Mock, patch

from test_staging_retention import policy, sample, entry
import staging_guard as guard

SITE = "example/site"
SOURCE = 37
ROOT = "snapshot"
GRANT = {"access_token": "example"}
DEFAULT = {"GITHUB_REF": "refs/heads/main", "GITHUB_RUN_ATTEMPT": "1",
           "GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": "fixture",
           "GITHUB_REPOSITORY": SITE}


def event(**changes):
    repo = {"id": 11, "full_name": SITE}
    job = dict(event="schedule", conclusion="success", status="completed",
               head_branch="main", head_sha="c" * 40, head_repository=dict(repo),
               workflow_id=SOURCE, run_attempt=1)
    return dict(action="completed", repository=repo, workflow_run={**job, **changes})


def complete(rows):
    return {".tag": "complete", "entries": [{".tag": "success", "metadata": row} for row in rows]}


class GuardTests(TestCase):
    def test_authorized_event(self):
        def allowed(payload):
            return guard.scheduled_build(payload, SITE, SOURCE)
        self.assertTrue(allowed(event()))
        for change in [dict(head_branch="other"), dict(event="push"),
                       dict(head_repository={"full_name": SITE, "id": 33}),
                       dict(head_repository={"full_name": "other/site", "id": 11}),
                       dict(status="in_progress"), dict(run_attempt=2), dict(conclusion="failure"),
                       dict(workflow_id=SOURCE + 1), dict(head_sha=""), dict(head_sha="short")]:
            self.assertFalse(allowed(event(**change)), change)
        self.assertFalse(allowed(dict(event(), action="requested")))
        self.assertFalse(allowed({}))
        self.assertFalse(guard.scheduled_build(event(), SITE, None))

    def test_manual_and_replays_are_read_only(self):
        config = policy(source_id=SOURCE, enabled=True)
        with patch.object(guard.Path, "read_text", return_value=json.dumps(event())):
            self.assertTrue(guard.apply_allowed(config, DEFAULT))
            for env in [dict(DEFAULT, GITHUB_EVENT_NAME="workflow_dispatch"),
                        dict(DEFAULT, GITHUB_RUN_ATTEMPT="2")]:
                self.assertFalse(guard.apply_allowed(config, env))
            for env in [dict(DEFAULT, GITHUB_REF="refs/heads/other"),
                        dict(DEFAULT, GITHUB_EVENT_NAME="pull_request")]:
                with self.assertRaises(ValueError):
                    guard.apply_allowed(config, env)
            for field in [dict(enabled=False), dict(enabled="true"), dict(source_id=99)]:
                with self.assertRaises(ValueError):
                    guard.apply_allowed(dict(config, **field), DEFAULT)

    def test_scope_is_restricted_and_checked(self):
        with patch.dict(guard.os.environ, {"DROPBOX_REFRESH_TOKEN": "example"}), \
             patch.object(guard.capacity, "post") as call:
            read = "files.metadata.read account_info.read"
            write = read + " files.content.write"
            for flag, target in [(False, read), (True, write)]:
                call.return_value = dict(GRANT, scope=target)
                self.assertEqual(guard.scoped_grant(write=flag), call.return_value)
                self.assertEqual(set(call.call_args.args[1]["scope"].split()), set(target.split()))
                for invalid in ["", read + " other", read if flag else write]:
                    call.return_value = dict(GRANT, scope=invalid)
                    with self.assertRaises(ValueError):
                        guard.scoped_grant(write=flag)

    def test_change_in_folder(self):
        with patch.object(guard, "scoped_grant", return_value=GRANT), \
             patch.object(guard, "checked_root", return_value="one"), \
             patch.object(guard, "folder", return_value="two"), \
             patch.object(guard, "inventory", return_value=sample()):
            with self.assertRaises(ValueError):
                guard.preview(policy())

    def test_unbound_root_and_shared_folder(self):
        source = {".tag": "folder", "id": ROOT, "path_lower": "/sample"}
        with patch.object(guard.capacity, "post", return_value=source) as call:
            with self.assertRaises(ValueError):
                guard.checked_root(policy(), GRANT)
            for key in ["sharing_info", "shared_folder_id", "symlink_info", "is_team_folder"]:
                call.return_value = dict(source, **{key: "other"})
                with self.assertRaises(ValueError):
                    guard.folder(policy(), "example")

    def test_revision_required(self):
        rows = sample()
        del rows[2]["rev"]
        with self.assertRaises(ValueError):
            guard.assess_plan(policy(), rows)

    def test_partition_no_synthetic_path(self):
        with patch.object(guard.capacity, "post", return_value={"entries": [{".tag": "folder"}], "has_more": False}):
            with self.assertRaises(ValueError):
                guard.partition("/sample", "example", False)

    def test_pagination_and_cursor_loop(self):
        page = dict(entries=[entry("one")], has_more=True, cursor="c")
        last = dict(entries=[entry("two")], has_more=False)
        with patch.object(guard.capacity, "post", side_effect=[page, last, page, page]):
            self.assertEqual(len(guard.partition("/sample", "example", False)), 2)
            with self.assertRaises(ValueError):
                guard.partition("/sample", "example", False)


class RetentionTests(TestCase):
    def setUp(self):
        self.config = policy(enabled=True, source_id=SOURCE)
        self.rows = sample()
        self.state, self.plan = guard.assess_plan(self.config, self.rows)
        self.selected = self.rows[2:5]
        self.remaining = self.rows[:2] + self.rows[5:]
        self.grant = self.enterContext(patch.object(guard, "scoped_grant", return_value=GRANT))
        self.start = self.enterContext(patch.object(guard, "checked_root", return_value=ROOT))
        self.folder = self.enterContext(patch.object(guard, "folder", return_value=ROOT))
        self.inventory = self.enterContext(patch.object(guard, "inventory", side_effect=[self.rows, self.remaining]))
        self.sleep = self.enterContext(patch.object(guard.time, "sleep"))
        self.read = self.enterContext(patch.object(guard.capacity, "post"))
        self.launch = self.enterContext(patch.object(guard, "submit_once", return_value=complete(self.selected)))

    def run_guard(self):
        guard.retire(self.config, self.rows, self.plan, ROOT)

    def test_whole_groups_via_file_revisions(self):
        self.assertEqual([c["size"] for c in self.plan], [5, 3])
        self.run_guard()
        self.launch.assert_called_once_with(self.selected, GRANT["access_token"])
        self.assertEqual(self.inventory.call_count, 2)
        self.assertTrue(all(row[".tag"] == "file" for row in self.selected))

    def test_async_and_no_repeated_write(self):
        self.launch.return_value = {".tag": "async_job_id", "async_job_id": "batch"}
        self.read.side_effect = [{".tag": "in_progress"}, complete(self.selected)]
        self.run_guard()
        self.assertEqual(self.read.call_count, 2)
        self.assertTrue(all(args.args[0].endswith("/delete_batch/check") for args in self.read.call_args_list))
        self.launch.assert_called_once()

    def test_changed_rev_or_inventory_blocks_before_write(self):
        changed = deepcopy(self.rows)
        changed[2]["rev"] = "later"
        for rows in [changed, self.rows + [entry("010101/new.dat", 1)]]:
            self.inventory.side_effect = [rows]
            with self.assertRaises(ValueError):
                self.run_guard()
            self.launch.assert_not_called()

    def test_root_replaced_or_plan_forged(self):
        self.start.return_value = "other"
        with self.assertRaises(ValueError):
            self.run_guard()
        self.start.return_value = ROOT
        self.plan[0]["path_lower"] = "/alternate"
        with self.assertRaises(ValueError):
            self.run_guard()
        self.launch.assert_not_called()

    def test_timeout_resolved_by_exact_readback(self):
        self.launch.side_effect = TimeoutError
        self.run_guard()
        self.launch.assert_called_once()

    def test_timeout_with_partial_result_aborts_without_resubmit(self):
        self.launch.side_effect = TimeoutError
        self.inventory.side_effect = [self.rows, self.remaining + self.selected[:1]]
        with self.assertRaises(ValueError):
            self.run_guard()
        self.launch.assert_called_once()

    def test_mixed_or_wrong_batch_responses_fail(self):
        for response in [{".tag": "failed"}, complete([]), complete(self.selected[::-1]),
                         {".tag": "complete", "entries": [{".tag": "failure"}] * 3}]:
            with self.assertRaises(ValueError):
                guard.check_batch(response, self.selected, "example")

    def test_postcondition_preserves_all_survivors(self):
        rows = deepcopy(self.remaining)
        rows[-1]["rev"] = "changed"
        self.inventory.side_effect = [self.rows, rows]
        with self.assertRaises(ValueError):
            self.run_guard()
        self.launch.assert_called_once()

    def test_live_entry_point_under_and_over_limit(self):
        env = dict(DEFAULT, STAGING_CAPACITY_POLICY=json.dumps(self.config))
        for kind, high, expected in [("workflow_dispatch", 12, "preview"),
                                     ("workflow_run", 13, "not-needed"),
                                     ("workflow_run", 12, "verified")]:
            out = StringIO()
            env["GITHUB_EVENT_NAME"] = kind
            env["STAGING_CAPACITY_POLICY"] = json.dumps(dict(self.config, high=high))
            self.inventory.side_effect = [self.rows, self.rows, self.remaining]
            with patch.dict(guard.os.environ, env), redirect_stdout(out), \
                 patch.object(guard.Path, "read_text", return_value=json.dumps(event())):
                self.assertEqual(guard.main(), 0, out.getvalue())
            self.assertIn("retention=" + expected, out.getvalue())
            self.assertNotIn("/sample", out.getvalue())
            self.assertEqual(self.launch.call_count, int(expected == "verified"))

    def test_failure_logs_have_no_source_fields(self):
        self.inventory.side_effect = ValueError("private detail")
        out = StringIO()
        env = dict(DEFAULT, GITHUB_EVENT_NAME="workflow_dispatch", STAGING_CAPACITY_POLICY=json.dumps(self.config))
        with patch.dict(guard.os.environ, env), redirect_stdout(out):
            self.assertEqual(guard.main(), 1)
        self.assertNotIn("private detail", out.getvalue())
        self.assertIn("status=snapshot-format", out.getvalue())
        self.launch.assert_not_called()


class RequestTests(TestCase):
    def test_only_revision_checked_file_paths_are_submitted(self):
        opener = Mock()
        opener.open.return_value = BytesIO(b'{}')
        rows = sample()
        _, items = guard.assess_plan(policy(), rows)
        selected = guard.select_versions(policy(), rows, items)
        with patch.object(guard, "build_opener", return_value=opener):
            guard.submit_once(selected, "example")
        request = opener.open.call_args.args[0]
        self.assertEqual(request.full_url, "https://api.dropboxapi.com/2/files/delete_batch")
        self.assertEqual(json.loads(request.data), {"entries": [
            {"path": row["path_lower"], "parent_rev": row["rev"]} for row in rows[2:5]
        ]})
        opener.open.assert_called_once()


if __name__ == "__main__":
    main()
