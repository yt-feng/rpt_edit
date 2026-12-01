"""Exercise the actual editorial pipeline with a public, attributed Eurostat example."""
from datetime import datetime
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from zoneinfo import ZoneInfo

from kc_commentary import KC_COMMENTARY_START, enrich_kc_commentary

SOURCE = "https://ec.europa.eu/eurostat/statistics-explained/index.php?title=Use_of_artificial_intelligence_in_enterprises"
ORIGINAL = ("Eurostat's 2025 survey found AI use among 17% of small businesses in the EU. "
            "For medium-sized firms the figure was 30.36%, rising to 55.03% among large firms. "
            "The survey covers enterprises with 10 or more employees and self-employed persons. "
            "These figures count enterprises using AI and do not measure the return on spending.")
BODY = """# 欧盟企业使用人工智能的规模差异

## 大小企业之间的落差

欧盟统计局的调查显示，2025 年欧盟小型企业中，17% 使用了人工智能，中型企业的比例为 30.36%，大型企业为 55.03%。调查涵盖至少有 10 名从业人员的企业。这个指标统计使用人工智能的企业占比，不能直接说明项目的回报。
"""


def main():
    with TemporaryDirectory() as temp:
        root = Path(temp)
        today = datetime.now(ZoneInfo("Asia/Shanghai")).date()
        output = enrich_kc_commentary(BODY, source_text=ORIGINAL, source_title="Use of artificial intelligence in enterprises",
            institution="Eurostat", source_url=SOURCE, report_dir=root, api_key=os.environ["DEEPSEEK_API_KEY"],
            base_url="https://api.deepseek.com", model=os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
            edition_date=max(today, KC_COMMENTARY_START))
        proof = json.loads((root / "kc_commentary.json").read_text())
        if proof["status"] != "web_supported":
            print("Public fixture returned", proof["status"], "after", proof.get("retrieved_count", 0), "verified pages;",
                  "fallback:", proof.get("validation_error"), proof.get("final_validation_error"), proof.get("error_type"),
                  "public query:", proof.get("query"))
            raise SystemExit(1)
        target = Path("_kc_public_example")
        target.mkdir(exist_ok=True)
        (target / "sample.md").write_text(output + f"\n原资料：[Eurostat]({SOURCE})\n", encoding="utf-8")
        (target / "result.json").write_text(json.dumps({k: proof[k] for k in (
            "status", "as_of", "method", "retrieved_count", "reference", "human_note_supplied")}, ensure_ascii=False))
        print("Verified public comparison:", proof["reference"]["publisher"], "—", proof["reference"]["title"])


if __name__ == "__main__":
    main()
