"""Offline fixtures for exact staging order and fail-closed selection."""

import copy
import unittest

from staging_retention import plan, fingerprint


def policy(**changes):
    return dict({"root": "/sample", "high": 12, "low": 7, "keep": 1, "suffix": ".dat"}, **changes)


def state(**changes):
    return dict({"capacity": "reached", "coverage": "complete",
                 "protected": "clear", "checkpoint": "unchecked"}, **changes)


def entry(path, size=None, day=1):
    row = {".tag": "folder", "path_lower": "/sample/" + path,
           "id": "id:" + path.replace("/", "_")}
    if size is not None:
        row.update({".tag": "file", "size": size, "rev": "first",
                    "server_modified": f"2001-01-{day:02}T00:00:00Z"})
    return row


def sample():
    return [entry("010101"), entry("010101/sub"), entry("010101/sub/x.dat", 2, 1),
            entry("010101/y.dat", 3, 4), entry("single.dat", 3, 2),
            entry("010105"), entry("010105/z.dat", 4, 5)]


class RetentionTests(unittest.TestCase):
    def test_inclusive_start_strict_stop_and_top_level_order(self):
        rows = sample()
        original = copy.deepcopy(rows)
        out = plan(policy(), iter(reversed(rows)), state())
        self.assertEqual([c["path_lower"] for c in out], ["/sample/010101", "/sample/single.dat"])
        self.assertEqual([c["id"] for c in out], ["id:010101", "id:single.dat"])
        self.assertEqual([(c["kind"], c["file_count"], c["size"]) for c in out],
                         [("folder", 2, 5), ("file", 1, 3)])
        self.assertEqual(out[0]["oldest"], rows[2]["server_modified"])
        self.assertEqual(out[0]["fingerprint"], fingerprint(rows[:4]))
        self.assertEqual(out[1]["fingerprint"], fingerprint([rows[4]]))
        self.assertEqual(rows, original)

    def test_below_start_and_one_group_stop(self):
        self.assertEqual(plan(policy(high=13), sample(), state(capacity="below")), [])
        self.assertEqual(len(plan(policy(low=8), sample(), state())), 1)

    def test_tie_break_by_path(self):
        rows = sample()
        rows[4]["server_modified"] = rows[2]["server_modified"]
        self.assertEqual(plan(policy(), reversed(rows), state())[0]["kind"], "folder")

    def test_no_partial_when_latest_group_would_be_needed(self):
        with self.assertRaises(ValueError):
            plan(policy(low=4), sample(), state())
        rows = sample()
        rows[-1]["server_modified"] = "2000-12-31T00:00:00Z"
        with self.assertRaises(ValueError):
            plan(policy(), rows, state())

    def test_mismatch_and_missing_coverage_fail(self):
        for field, value in (("capacity", "below"), ("protected", "overlap"),
                             ("coverage", "incomplete"), ("checkpoint", "different")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                plan(policy(), sample(), state(**{field:value}))
        with self.assertRaises(ValueError):
            plan(policy(keep=3), sample(), state())
        with self.assertRaises(ValueError):
            plan(policy(suffix=".bin"), sample(), state())

    def test_reject_missing_or_duplicate_ids_and_ambiguous_paths(self):
        for field, value in (("id", None), ("id", ""), ("id", sample()[0]["id"]),
                             ("path_lower", "/samples/other"), ("path_lower", "/sample"),
                             ("path_lower", "/sample/../z"), ("path_lower", "/sample//x"),
                             ("path_lower", "/sample/010101"), ("path_display", "/other/side"),
                             ("name", "not-the-same"), ("size", True), ("size", -1),
                             ("server_modified", "bad"), (".tag", "link")):
            rows = sample()
            rows[4][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                plan(policy(), rows, state())

    def test_reject_links_and_unreadable_children(self):
        for field, value in (("symlink_info", {}), ("shortcut_info", {"target": "other"}),
                             ("is_link", True), ("is_symlink", True), ("link_target", "other"),
                             ("shared_folder_id", "external"), ("is_downloadable", False),
                             ("sharing_info", {"read_only": True})):
            rows = sample()
            rows[2][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                plan(policy(), rows, state())

    def test_empty_top_level_folder_never_selected_or_counted(self):
        out = plan(policy(), [entry("empty")] + sample(), state())
        self.assertEqual(len(out), 2)
        self.assertNotIn("/sample/empty", [row["path_lower"] for row in out])

    def test_incomplete_tree_never_selected(self):
        rows = sample()
        del rows[1]
        with self.assertRaises(ValueError):
            plan(policy(), rows, state())
        with self.assertRaises(ValueError):
            plan(policy(), sample() + [entry("010101/empty")], state())

    def test_date_order_ambiguity(self):
        for group in ("20010101", "20000101", "010132"):
            rows = sample() + [entry(group), entry(group + "/item.dat", 1, 1)]
            with self.subTest(group=group), self.assertRaises(ValueError):
                plan(policy(), rows, state())

    def test_reordered_snapshot_matches_but_changes_do_not(self):
        rows = sample()
        self.assertEqual(fingerprint(rows), fingerprint(reversed(rows)))
        for key, value in (("rev", "next"), ("size", 7), ("id", "new"), ("content_hash", "changed")):
            changed = copy.deepcopy(rows)
            changed[2][key] = value
            self.assertNotEqual(fingerprint(rows), fingerprint(changed))
        self.assertNotEqual(fingerprint(rows), fingerprint(rows[1:]))

    def test_invalid_watermarks(self):
        for change in ({"low":12}, {"low":0}, {"keep":False}, {"high":None}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                plan(policy(**change), sample(), state())


if __name__ == "__main__":
    unittest.main()
