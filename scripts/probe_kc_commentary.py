"""Exercise the actual editorial pipeline with a public, attributed Eurostat example."""
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from html.parser import HTMLParser
from zoneinfo import ZoneInfo
from types import SimpleNamespace

from kc_commentary import KC_COMMENTARY_START, enrich_kc_commentary
import push_portal_translated_to_wechat_drafts as wechat

SOURCE = "https://ec.europa.eu/eurostat/statistics-explained/index.php?title=Use_of_artificial_intelligence_in_enterprises"
ORIGINAL = ("Eurostat's 2025 survey found AI use among 17% of small businesses in the EU. "
            "For medium-sized firms the figure was 30.36%, rising to 55.03% among large firms. "
            "The survey covers enterprises with 10 or more employees and self-employed persons. "
            "These figures count enterprises using AI and do not measure the return on spending.")
BODY = """# 欧盟企业使用人工智能的规模差异

## 大小企业之间的落差

欧盟统计局的调查显示，2025 年欧盟小型企业中，17% 使用了人工智能，中型企业的比例为 30.36%，大型企业为 55.03%。调查涵盖至少有 10 名从业人员的企业。这个指标统计使用人工智能的企业占比，不能直接说明项目的回报。
"""


def check_rendered_citation(markdown, reference):
    class Links(HTMLParser):
        def __init__(self):
            super().__init__()
            self.destinations = set()

        def handle_starttag(self, tag, attrs):
            if tag == "a":
                self.destinations.add(dict(attrs).get("href"))

    title = markdown.splitlines()[0].removeprefix("# ")
    content, *_ = wechat.render_fitted_wechat_html(markdown, title, wechat.BRAND, {}, [], "",
        wechat.BOTTOM_DISCLAIMER, "", "Eurostat", 1200, 19000, 50000, complete_comments=True)
    links = Links()
    links.feed(content)
    links.close()
    if reference["url"] not in links.destinations or reference["publisher"] not in content:
        raise ValueError("Public sample citation absent from WeChat HTML")


def main():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        # Fixture direction is public. It seeds a topic, never a URL, report, or answer.
        (root / "kc_editor_notes.md").write_text(
            "公开检索词：United States business AI adoption firm size Census survey", encoding="utf-8")
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        from pdf_to_xhs_batch import call_deepseek
        from wechat_editorial_output import KC_READER, attributed_excerpt, reading_prompt
        args = SimpleNamespace(deepseek_base_url="https://api.deepseek.com",
                               model=os.getenv("DEEPSEEK_MODEL") or "deepseek-flash")
        prompt = reading_prompt(ORIGINAL, "Use of artificial intelligence in enterprises", "欧盟统计局", 350)
        draft = call_deepseek(prompt, args, "WeChat article", temperature=0.38, system_content=KC_READER)
        reading = attributed_excerpt(draft, "欧盟统计局", reading=True)
        if "**KC解读**" not in reading or "原文译摘" in reading:
            raise ValueError("Public fixture did not produce an attributed reading")
        output = enrich_kc_commentary(reading, source_text=ORIGINAL, source_title="Use of artificial intelligence in enterprises",
            institution="Eurostat", source_url=SOURCE, report_dir=root, api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url="https://api.deepseek.com", model=os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
            edition_date=max(today, KC_COMMENTARY_START))
        proof = json.loads((root / "kc_commentary.json").read_text())
        if proof["status"] != "web_supported":
            print("Public fixture returned", proof["status"], "after", proof.get("retrieved_count", 0), "verified pages;",
                  "fallback:", proof.get("validation_error"), proof.get("final_validation_error"), proof.get("error_type"),
                  "public query:", proof.get("query"), "editorial review of public fixture:",
                  proof.get("review_correction"), proof.get("remaining_objection"))
            raise SystemExit(1)
        check_rendered_citation(output, proof["reference"])
        target = Path("_kc_public_example")
        target.mkdir(exist_ok=True)
        (target / "sample.md").write_text(output + f"\n原资料：[Eurostat]({SOURCE})\n", encoding="utf-8")
        (target / "result.json").write_text(json.dumps({k: proof[k] for k in (
            "status", "as_of", "method", "retrieved_count", "retrieved_via", "reference", "human_note_supplied", "query_from_editor")}, ensure_ascii=False))
        print("Verified public comparison:", proof["reference"]["publisher"], "—", proof["reference"]["title"])


if __name__ == "__main__":
    main()
