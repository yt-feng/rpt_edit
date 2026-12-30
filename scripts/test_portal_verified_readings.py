#!/usr/bin/env python3
"""Offline integrity, publication and retry tests. No publishing credentials."""
from copy import deepcopy
from datetime import date, timedelta
import io
import json
from pathlib import Path
import tarfile
import tempfile
import unittest
from unittest.mock import patch

import portal_verified_readings as intake
from portal_verified_readings import digest, encoded, delivery, site

TODAY = date(2026, 9, 23)
RUN = {"id": 678, "head_sha": "c" * 40, "status": "completed", "conclusion": "failure",
       "created_at": "2026-09-22T16:04:00Z", "event": "workflow_dispatch", "head_branch": "main",
       "path": ".github/workflows/" + intake.WORKFLOW, "repository": {"id": 11}, "head_repository": {"id": 11}}
ISSUE = "Market study volume 4-260922.pdf"
REPORT = {"id": "1" * 24, "filename": ISSUE, "title": ISSUE[:-4], "available": True, "date_folder": "260922"}
CHECK = "draft_payload_1.json"
SUMMARY = "wechat_draft_summary.json"
PREP = "progressive_prepared.json"
INDEX = intake.ROOT + "index.json"


def proof(fields):
    return {**fields, "audit_sha256": digest(encoded(fields))}


def fixture():
    account = next(iter(delivery.ACCOUNT_NAMES))
    source = {"source_pdf": "07-" + ISSUE, "content_sha256": "d" * 64, "account": account,
              "selected": True, "staged_name": "0001-07-" + ISSUE, "report_relative": "part/one"}
    sid = digest((source["source_pdf"] + "\0" + source["content_sha256"]).encode())
    source["source_id"] = sid
    group = {"account": account, "source_ids": [sid]}
    group["group_id"] = digest(encoded(group))
    plan = {"source_run_id": str(RUN["id"]), "source_execution_sha": RUN["head_sha"], "date_folder": "260922",
            "sources": [source], "articles_per_draft": 3, "groups": [group], "schema_version": 1}
    plan["plan_sha256"] = digest(encoded(plan))
    item = {"title": "Market study volume 4", "content": "<p>" + "A measured assessment of demand. " * 10 + "</p>"}
    articles = [item]
    metadata = {"source_report_name": source["staged_name"]}
    common = {"source_id": sid, "content_sha256": source["content_sha256"]}
    hashes = ["a" * 64]
    audit = proof({**common, "source_image_sha256": hashes})
    row = {"wechat_title": item["title"], "source_report_name": ISSUE, "report_dir": "temp/one",
           "source_image_count": 1, "source_image_sha256": hashes, "account": account}
    draft = {"article_count": 1, "account": account, "media_id": "internal-proof", "report_dirs": ["temp/one"],
             "status": "verified", "group_key": intake.draft_group_key(articles, account=account),
             "payload": "private/" + CHECK, "draft_get": {**dict.fromkeys(intake.PROOFS, True),
             "article_count": 1, "expected_article_count": 1}}
    summary = {"drafts": [draft], "dry_run": False, "publish": False, "status": "verified",
               "expected_source_count": 1, "source_report_count": 1, "input_selected_count": 1, "draft_count": 1,
               "skipped_generation_failure_count": 0, "skipped_title_policy_count": 0, "articles": [row], "selected_count": 1}
    files = {SUMMARY: summary, "progressive_sources.json": {"one": sid},
             "progressive_group.json": {"complete": True, "plan_sha256": plan["plan_sha256"], "group_id": group["group_id"]},
             "progressive_figures.json": {sid: deepcopy(audit)},
             PREP: {"metadata": {sid: proof({**common, "metadata": {"source_report_name": ISSUE}})},
                    "audits": {sid: audit}, "articles": {sid: {**row, "article": deepcopy(item), "source_metadata": deepcopy(metadata)}}},
             CHECK: {"articles": articles, "source_reports": [metadata], "account": account}}
    return plan, group, files


def pack(entries):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w:gz") as archive:
        for key, value in entries:
            item = tarfile.TarInfo(key)
            raw = encoded(value)
            item.size = len(raw)
            archive.addfile(item, io.BytesIO(raw))
    return out.getvalue()


class Missing(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}


class MemoryStore:
    def __init__(self, plan, group, files):
        prefix = delivery.progressive_prefix(plan["source_run_id"], plan["date_folder"])
        self.key = prefix + "/groups/" + group["group_id"] + ".tar.gz"
        self.items = {prefix + "/plan.json": encoded(plan), self.key: pack(files.items())}
        self.writes = []

    def get_object(self, *, Bucket, Key):
        if Key not in self.items:
            raise Missing()
        data = self.items[Key]
        return {"Body": io.BytesIO(data), "ETag": digest(data), "Metadata": {"sha256": digest(data)}}

    def put_object(self, *, Bucket, Key, Body, ContentType, **guard):
        if not Key.startswith(intake.ROOT) or ContentType != "application/json":
            raise AssertionError
        if Key in self.items:
            if guard.get("IfMatch") != digest(self.items[Key]):
                raise ValueError("changed")
        elif guard != {"IfNoneMatch": "*"}:
            raise ValueError("invalid create")
        self.writes.append(Key)
        self.items[Key] = Body


class VerifiedReadingsTests(unittest.TestCase):
    def setUp(self):
        self.plan, self.group, self.files = fixture()
        self.client = MemoryStore(self.plan, self.group, self.files)
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        self.run_row = deepcopy(RUN)
        mock = patch.object(delivery, "github_json", return_value={"workflow_runs": [self.run_row]})
        self.get_runs = mock.start()
        self.addCleanup(mock.stop)

    def build(self, label="a", reports=None, prior=None, *, commit=True, day=TODAY):
        archive = self.root / label
        return intake.materialize(self.client, "bucket", archive, {"items": reports if reports is not None else [REPORT]},
                                  prior or {}, day, commit=commit)

    def test_group_is_bound_and_public_schema_is_minimal(self):
        stats = self.build()
        self.assertEqual(stats["new"], 1)
        rows = site.load_blog_archive(self.root / "a", intake.START)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]["date"], TODAY.isoformat())
        self.assertEqual(rows[0]["source_binding"], site.ISSUE_BINDING)
        body = encoded([rows, [json.loads(self.client.items[k]) for k in self.client.writes]])
        for forbidden in (b"temp/one", b"private/", b"internal-proof", b"media_id", b"source_run_id",
                          b"source_image_sha256", b"source_execution_sha", b"source_pdf", b"plan_sha256"):
            self.assertNotIn(forbidden, body)
        self.assertEqual(len(self.client.writes), 2)

    def test_no_acceptance_from_an_incomplete_or_edited_group(self):
        for flag in intake.PROOFS:
            altered = deepcopy(self.files)
            altered[SUMMARY]["drafts"][0]["draft_get"][flag] = False
            with self.assertRaises(ValueError):
                intake.group_records(self.plan, self.group, altered)
        for path, value in [
            (("progressive_group.json", "complete"), False), (("progressive_group.json", "plan_sha256"), "other"),
            ((SUMMARY, "dry_run"), True), ((SUMMARY, "publish"), True), ((SUMMARY, "source_report_count"), 2),
            ((SUMMARY, "drafts", 0, "media_id"), ""), ((SUMMARY, "drafts", 0, "group_key"), "wrong"),
            ((SUMMARY, "drafts", 0, "draft_get", "expected_article_count"), 2), ((SUMMARY, "articles", 0, "report_dir"), "bad"),
            ((CHECK, "articles", 0, "content"), "changed"), ((CHECK, "source_reports", 0, "source_report_name"), "other"),
            ((PREP, "audits", self.group["source_ids"][0], "audit_sha256"), "changed"),
            ((PREP, "metadata", self.group["source_ids"][0], "content_sha256"), "changed"),
        ]:
            with self.subTest(path=path):
                altered = deepcopy(self.files)
                node = altered
                for key in path[:-1]:
                    node = node[key]
                node[path[-1]] = value
                with self.assertRaises((KeyError, ValueError)):
                    intake.group_records(self.plan, self.group, altered)

    def test_pending_or_defective_neighbor_does_not_hold_a_verified_group(self):
        pending = deepcopy(self.files)
        pending["progressive_group.json"]["complete"] = False
        def plans(*args):
            yield self.plan
            self.client.items[self.client.key] = pack(pending.items())
            yield self.plan
            self.client.items[self.client.key] = b"bad"
            yield self.plan
        with patch.object(intake, "recent_plans", plans):
            stats = self.build()
        self.assertEqual((stats["ready"], stats["pending_groups"], stats["groups_deferred"]), (1, 1, 1))

    def test_archives_are_never_extracted(self):
        for entries in [[("../outside.json", {})], [("sub/file.json", {})], [(SUMMARY, {}), (SUMMARY, {})]]:
            with self.assertRaises(ValueError):
                intake.read_receipt(pack(entries))
        sample = pack([("ignore.json", {"never": "read"}), (CHECK, {"ok": True})])
        self.assertEqual(intake.read_receipt(sample), {CHECK: {"ok": True}})
        with patch.object(intake, "MAX_BYTES", len(sample) + 1), self.assertRaises(ValueError):
            intake.read_receipt(sample)

    def test_reject_untrusted_or_unfinished_sources(self):
        for keys in ({"event": "pull_request"}, {"head_branch": "other"}, {"head_sha": "e"*40}, {"status": "in_progress"},
                     {"head_repository": {"id": 2}}, {"conclusion": "cancelled"}, {"path": "other"}):
            self.get_runs.return_value = {"workflow_runs": [{**RUN, **keys}]}
            self.assertEqual(self.build(commit=False)["ready"], 0)
        self.assertEqual(self.client.writes, [])

    def test_rehearsal_has_no_storage_effect_and_uses_the_same_slug(self):
        self.assertEqual(self.build(commit=False)["ready"], 1)
        self.assertFalse(self.client.writes)
        self.assertEqual(self.build("b")["ready"], 1)
        self.assertEqual(site.load_blog_archive(self.root/"a", intake.START), site.load_blog_archive(self.root/"b", intake.START))

    def test_cache_survives_cleanup_and_refreshes_without_duplicate_writes(self):
        self.assertEqual(self.build()["new"], 1)
        self.assertEqual(self.build("b")["retained"], 1)
        self.client.items.pop(self.client.key)
        self.get_runs.side_effect = TimeoutError
        stats = self.build("c", day=TODAY + timedelta(days=20))
        self.assertEqual((stats["retained"], stats["inventory_deferred"]), (1, 1))
        self.assertEqual(len(self.client.writes), 2)

    def test_primary_archive_wins_and_removal_does_not_revive_it(self):
        self.build()
        shard = next((self.root/"a").glob("????????/*.json"))
        before = shard.read_bytes()
        self.assertEqual(self.build()["absorbed"], 1)
        self.assertEqual(before, shard.read_bytes())
        self.assertEqual(self.build("other")["ready"], 0)

    def test_recheck_retirement_policy_availability_and_ambiguous_identity(self):
        self.build()
        for reports in ([], [dict(REPORT, available=False)], [dict(REPORT, bank_code="JEF")],
                        [REPORT, dict(REPORT, id="2"*24)], [dict(REPORT, id="2"*24)]):
            self.assertEqual(self.build("other", reports)["ready"], 0)
        self.assertEqual(self.build("other", prior={"retired_report_ids": [REPORT["id"]]})["ready"], 0)
        slug = site.load_blog_archive(self.root/"a", intake.START)[0]["slug"]
        self.assertEqual(self.build("other", prior={"member_only_blog_slugs": [slug]})["ready"], 0)
        with patch.object(intake, "split_hard_blocked_blog_articles", return_value=([], [1])):
            self.assertEqual(self.build("other")["ready"], 0)

    def test_replay_persists_when_a_confirmed_archived_alias_appears(self):
        issue = "BofA-Market study volume 4-260922.pdf"
        active = dict(REPORT, bank_code="BofA", filename=issue, title=issue[:-4])
        copy = dict(active, id="2"*24, available=False, pdf_archived=True)
        for key in ("filename", "title"):
            copy[key] = copy[key].replace("BofA-", "BofA Securities-")
        bundle = dict(source_report_name="0001-07-" + copy["filename"], source_binding=site.ISSUE_BINDING,
                      fingerprint="3"*64, title="Market study", slug="example", content="<p>Reading</p>")
        for reports in ([active], [active, copy], [copy, active]):
            self.assertEqual(intake.eligible([bundle], {"items": reports}, {}), {bundle["fingerprint"]: active["id"]})
        self.assertFalse(intake.eligible([bundle], {"items": [copy]}, {}))
        self.assertFalse(intake.eligible([bundle], {"items": [dict(active, pdf_archived=True)]}, {}))
        self.assertFalse(intake.eligible([bundle], {"items": [active, copy]}, {"retired_report_ids": [active["id"]]}))
        self.assertFalse(intake.eligible([bundle], {"items": [active, copy]}, {"member_only_blog_slugs": ["example"]}))

    def test_corrupt_retained_record_or_conflicting_write_stops_build(self):
        self.build()
        self.client.items[self.client.writes[0]] = b"{}"
        with self.assertRaises(ValueError):
            self.build("next")
        with self.assertRaises(ValueError):
            intake.put_verified(self.client, "bucket", INDEX, {"schema": 999}, version="expired")

    def test_lost_ack_requires_identical_readback(self):
        put = self.client.put_object
        def write(**kwargs):
            put(**kwargs)
            raise TimeoutError
        with patch.object(self.client, "put_object", side_effect=write):
            self.assertEqual(self.build()["ready"], 1)
        self.assertEqual(len(self.client.writes), 2)


if __name__ == "__main__":
    unittest.main()
