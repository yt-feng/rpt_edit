import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

import build_portal_suite_site as site
import merge_chart_search_index as charts
import publish_static_slot as publisher
from portal_report_visibility import member_only_report, public_catalog_projection, retirement_floor, filtered_runtime_inputs
from restore_portal_private_runtime import restore
from test_publish_static_slot import FakeR2


class MemberOnlyPublication(unittest.TestCase):
    def test_issuer_not_incidental_mention(self):
        for item in [
            {"institution":"Jefferies Research"}, {"bank_name":"傑富瑞集團"}, {"bank_code":"JEF"},
            {"filename":"14-JEF-Coverage.pdf"}, {"title_zh":"富瑞：科技业"}, {"title":"Ｊｅｆｆｅｒｉｅｓ - rates"},
        ]:
            self.assertTrue(member_only_report(item), item)
        self.assertFalse(member_only_report({"title":"GS – Jefferies Group Earnings", "bank_code":"GS"}))
        self.assertFalse(member_only_report({"title":"Jefferson technology", "bank_code":"XYZ"}))

    def test_failed_locale_work_can_resume_only_from_verified_private_checkpoint(self):
        import build_portal_locales as locales
        from offline_translation import MODEL_ID
        import read_private_locale_checkpoint as private
        from validate_portal_locale_checkpoint import CheckpointValidationError
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            cache = root / "cache.json.gz"
            restored = root / "resume.json.gz"
            cache.write_bytes(gzip.compress(json.dumps(locales.empty_cache(MODEL_ID, provider="hymt")).encode()))
            client = FakeR2()
            state = {"release_id": "a"*32}
            self.assertFalse(private.restore_resume(client, "bucket", state, restored))
            private.save_resume(client, "bucket", state, cache)
            self.assertEqual(set(client.objects), {private.RESUME_KEY})
            self.assertFalse(private.restore_resume(client, "bucket", {"release_id":"b"*32}, restored))
            self.assertTrue(private.restore_resume(client, "bucket", state, restored))
            self.assertEqual(cache.read_bytes(), restored.read_bytes())
            cache.write_bytes(b"broken")
            with self.assertRaises(CheckpointValidationError):
                private.save_resume(client, "bucket", state, cache)
            self.assertTrue(private.restore_resume(client, "bucket", state, restored))
            client.objects[private.RESUME_KEY]["metadata"]["sha256"] = "0"*64
            self.assertFalse(private.restore_resume(client, "bucket", state, restored))

    def test_shared_checkpoint_omits_private_stale_and_ambiguous_titles(self):
        from project_portal_title_checkpoint import project
        rows = [{"title": title, "bank_code": bank} for title, bank in
                (("current", "GS"), ("restricted", "JEF"), ("collision", "JEF"), ("collision", "GS"))]
        cache = {"schema_version": 1, "provider": "offline", "entries": {
            key: {"model":"m","prompt_version":"v","source":key,"title_zh":"观点","private_context":"never export"}
            for key in ("current", "restricted", "stale title", "collision")}}
        result = project(cache, {"items": rows})
        self.assertEqual(set(result["entries"]), {"current"})
        self.assertNotIn("never export", json.dumps(result))

    def test_python_and_worker_agree_on_attribution(self):
        fields = ("bank", "bank_code", "bank_name", "institution", "institution_name", "institution_cn",
                  "institution_en", "broker", "publisher", "org", "orgName", "securities", "display_title",
                  "source_report_name", "title_en", "title_cn", "report_title", "filename", "title_zh", "title")
        values = ["Jefferies Research", "１-ＪＥＦ：主题", "【富瑞】消费", "Jef\u200bferies", "高盛观点：富瑞",
                  "GS – Jefferies Group Earnings", "Jefferson Tech", "傑富瑞", "JEFX", "xJEF", ""]
        samples = [{k:v} for k in fields for v in values]
        worker = (Path(__file__).resolve().parents[1]/"workers/portal-suite-worker/src/index.js").read_text()
        function = worker.split("function isJefferiesReport(",1)[1].split("\n}",1)[0]
        code = "function isJefferiesReport(" + function + "\n}\n" + (
            "console.log(JSON.stringify(JSON.parse(require('node:fs').readFileSync(0)).map(isJefferiesReport)))"
        )
        actual = json.loads(subprocess.check_output(["node","-e",code], input=json.dumps(samples).encode()))
        self.assertEqual(actual,[member_only_report(row) for row in samples])

    def test_full_build_and_immutable_private_restore(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            public = root/"site"
            private = root/"runtime"
            (root/"src").mkdir()
            records = [{"id":"cb1101", "title":"GS – Generic coverage", "bank_code":"GS", "date_folder":"261208"},
                       {"id":"aa1102", "title":"JEF – Current exclusive", "bank_code":"JEF", "date_folder":"261208"}]
            historical = {"id":"fe1103", "title":"JEF – Hist exclusive", "bank_name":"杰富瑞", "date_folder":"260424"}
            site.write_json(root/"catalog", {"items":records})
            site.write_json(root/"history", {"items":[historical]})
            site.write_json(root/"search", {"items":[{"id":records[0]["id"], "text":"public sample"},
                                                     {"id":records[1]["id"], "text":"privatecurrenttext"}]})
            site.write_json(root/"prior", {"items":[{"id":"cb1101", "text":"neverexport"},
                                                   {"id":"aa1102", "text":"longer verified privatecurrenttext"}]})
            site.write_json(root/"rules", {"groups":[]})
            (root/"text").mkdir()
            (root/"text"/"shard_a.json.gz").write_bytes(gzip.compress(json.dumps({
                "fe1103":"privatehistorytext", "orphan":"orphansentinel"}).encode()))
            args = ["build", "--catalog-path", str(root/"catalog"), "--site-src", str(root/"src"),
                    "--output-dir", str(public), "--private-runtime-dir", str(private),"--previous-member-text",str(root/"prior"),
                    "--archive-catalog-path", str(root/"archive"), "--bank-catalog-root", str(root/"none"),
                    "--history-catalog", str(root/"history"), "--history-text-dir", str(root/"text"),
                    "--mineru-root", str(root/"none"), "--search-index-path", str(root/"search"),
                    "--password-rules", str(root/"rules"), "--wechat-drafts-root", str(root/"none"),
                    "--blog-archive-root", str(root/"none"), "--bbg-archive-root", str(root/"bbg")]
            with patch.object(sys,"argv",args):
                self.assertEqual(site.main(),0)
            for path in public.rglob("*"):
                if path.is_file():
                    for token in ("aa1102","fe1103","privatecurrenttext","privatehistorytext","orphansentinel",
                                  "reports/institutions/jefferies/","Hist exclusive","Current exclusive"):
                        self.assertNotIn(token, path.read_text(), (path,token))
            self.assertTrue((public/"reports/cb1101.html").exists())
            self.assertEqual(json.loads((public/"data/catalog.json").read_bytes()),
                             public_catalog_projection(json.loads((private/"data/catalog.json").read_bytes())))
            self.assertEqual(set(json.loads((private/"restricted_paths.json").read_bytes())["reports"]), {"aa1102","fe1103"} | retirement_floor())
            compact = json.loads((private/"data/catalog.json").read_bytes())["member_only_text"]
            self.assertEqual(compact["items"], [])
            private_catalog=json.loads((private/"data/catalog.json").read_bytes())
            self.assertEqual({r["id"] for r in private_catalog["items"]}, {"cb1101"})
            self.assertEqual(set(private_catalog["retired_report_ids"]),{"aa1102","fe1103"} | retirement_floor())
            self.assertNotIn("member_only_text",(public/"data/catalog.json").read_text())
            self.assertNotIn("retired_report_ids",(public/"data/catalog.json").read_text())
            for file in (private/"data/catalog.json",private/"data/search_index.json",root/"search"):
                for term in ("Hist exclusive","Current exclusive","privatehistorytext","privatecurrenttext","neverexport"):
                    self.assertNotIn(term, file.read_text())
            self.assertIn("public sample", (private/"data/search_index.json").read_text())
            release = "a"*32
            client = FakeR2()
            _,_,manifest = publisher.sync_runtime_data(client,"bucket",private,release,public_root=public)
            self.assertNotEqual(manifest["files"]["catalog.json"]["sha256"],
                                manifest["files"]["catalog.json"]["public_projection"]["sha256"])
            restore(client,"bucket",release,root/"restored", public)
            self.assertEqual((root/"restored/data/catalog.json").read_bytes(), (private/"data/catalog.json").read_bytes())
            (public/"data/search_index.json").write_text("{}")
            with self.assertRaisesRegex(ValueError,"public file differs"):
                restore(client,"bucket",release,root/"restored", public)

    def test_locale_only_restore_migrates_verified_old_private_runtime_without_copying_member_text(self):
        with tempfile.TemporaryDirectory() as tmp:
            root=Path(tmp); public=root/"pub"; private=root/"private"; restored=root/"restored"
            old={"schema_version":1,"items":[{"id":"safe","bank_code":"GS"},{"id":"old","bank_name":"富瑞"}],
                 "item_count":2,"member_only_blog_slugs":["old-blog"],"member_only_text":{"items":[{"id":"old","text":"private report"}]}}
            index={"item_count":2,"items":[{"id":"old","text":"private report"},{"id":"safe","text":"ordinary"}]}
            for dest,cat,idx in [(private,old,index),(public,public_catalog_projection(old),{"items":[index["items"][1]]})]:
                site.write_json(dest/"data/catalog.json",cat);site.write_json(dest/"data/search_index.json",idx);site.write_json(dest/"data/password_rules.json",{})
            r2=FakeR2();release="a"*32
            publisher.sync_runtime_data(r2,"test",private,release,public_root=public)
            restore(r2,"test",release,restored,public)
            actual=json.loads((restored/"data/catalog.json").read_bytes())
            self.assertEqual(actual["items"],old["items"][:1]);self.assertEqual(actual["member_only_text"]["items"],[])
            self.assertIn("old",actual["retired_report_ids"]);self.assertEqual(actual["member_only_blog_slugs"],["old-blog"])
            self.assertNotIn("private report",(restored/"data/search_index.json").read_text())
            self.assertIn("private report",(private/"data/search_index.json").read_text())

    def test_retired_source_id_never_remaps_body_or_republishes_old_blog_alias(self):
        with tempfile.TemporaryDirectory() as tmp:
            p=Path(tmp);text=p/"texts";text.mkdir()
            site.write_json(p/"history",{"items":[{"id":"retired","title":"Identical report","bank_code":"GS"}]})
            (text/"shard_00.json.gz").write_bytes(gzip.compress(json.dumps({"retired":"removed body"}).encode()))
            out,bodies,_=site.merge_history_catalog({"items":[{"id":"safe","title":"Identical report","bank_code":"GS"}]},
                                                    p/"history",text,{"retired"})
            self.assertEqual([x["id"] for x in out["items"]],["safe"]);self.assertEqual(bodies,{})
        self.assertEqual(site.prepare_blog_discovery([{"slug":"old","title":"No issuer label","source_report_id":"retired"}],[],set(),{"retired"}),[])
        self.assertEqual(site.prepare_blog_discovery([{"slug":"renamed","title":"No issuer label","legacy_slugs":["old"]}],[],{"old"}),[])

    def test_blog_source_and_chart_visibility(self):
        jeff={"id":"abc","title":"Generic note","bank_name":"杰富瑞"}
        blocked={"slug":"notes-a","source_report_id":"abc","title":"深度解读","legacy_slugs":["old-a"]}
        news={"slug":"news","title":"市场回顾","content":"<p>News mentions Jefferies Research.</p>"}
        removed=set()
        self.assertEqual([r["slug"] for r in site.prepare_blog_discovery([blocked,news], [jeff],removed)],["news"])
        self.assertEqual(removed,{"notes-a","old-a"})
        self.assertEqual(site.blog_related_institution_hubs("Jefferies Research","",""),[])
        with tempfile.TemporaryDirectory() as temp:
            base=Path(temp)
            for path,data in {"search":{"items":[]}, "catalog":{"items":[jeff]}, "private":{"items":[{"id":"abc","text":"base"}]},
                              "charts":{"schema_version":1,"reports":[
                                  {"report_id":"abc","title":"Metadata-free","chart_count":1,"search_text":"privatemetric","charts":[{"image_id":"f"*64}]},
                                  {"title":"JEF - unlinked","chart_count":1},
                                  {"title":"Economic news","chart_count":1}]}}.items():
                site.write_json(base/path,data)
            with patch.object(sys,"argv",["charts","--search-index",str(base/"search"),"--catalog",str(base/"catalog"),
                    "--private-search-index",str(base/"private"),"--chart-index",str(base/"charts"),"--chart-output",str(base/"out")]):
                charts.main()
            chart=json.loads((base/"out").read_bytes())
            self.assertEqual([r["title"] for r in chart["reports"]], ["Economic news"])
            self.assertEqual(chart["item_count"],1)
            self.assertEqual(json.loads((base/"catalog").read_bytes())["retired_chart_ids"],["f"*64])
            self.assertNotIn("f"*64,(base/"out").read_text())
            self.assertNotIn("privatemetric",(base/"private").read_text())
            self.assertEqual(json.loads((base/"private").read_bytes())["items"],[])
            self.assertNotIn("privatemetric",(base/"search").read_text())


if __name__ == "__main__":
    unittest.main()
