"""Read-only checks and synthetic release events."""

from unittest import TestCase, main
from unittest.mock import patch
from test_staging_retention import policy, sample
import staging_guard as guard


class GuardTests(TestCase):
    def test_authorized_event(self):
        run = dict(event="schedule", conclusion="success", head_branch="main",
                   head_sha="example", head_repository={"full_name": "sample/site"})
        def allowed(event="workflow_run", **changes):
            return guard.scheduled_build(event, {"workflow_run": {**run, **changes}}, "sample/site", "example")
        self.assertTrue(allowed())
        self.assertFalse(allowed("workflow_dispatch"))
        self.assertFalse(allowed(head_branch="other"))
        self.assertFalse(allowed(head_repository={"full_name":"another/site"}))
        self.assertFalse(allowed(conclusion="failure"))
        self.assertFalse(allowed(head_sha="obsolete"))

    def test_plan_matches_oldest(self):
        state, items = guard.assess_plan(policy(), sample())
        self.assertEqual(state["capacity"], "reached")
        self.assertEqual([it["size"] for it in items], [5, 3])

    def test_change_in_folder(self):
        with patch.object(guard.capacity,"access_token",return_value="sample"), \
             patch.object(guard,"folder",side_effect=["a","b"]), \
             patch.object(guard,"inventory",return_value=sample()):
            with self.assertRaises(ValueError):
                guard.preview(policy())

    def test_revision_required(self):
        rows=sample()
        del rows[2]["rev"]
        with self.assertRaises(ValueError):
            guard.assess_plan(policy(),rows)

    def test_partition_no_synthetic_path(self):
        with patch.object(guard.capacity,"post",return_value={"entries":[{".tag":"folder"}],"has_more":False}):
            with self.assertRaises(ValueError):
                guard.partition("/sample","demo",False)


if __name__ == "__main__":
    main()
