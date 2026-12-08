"""One-off preview of three already archived public excerpts. No WeChat API calls."""
import json, os, re, tempfile
from pathlib import Path
from types import SimpleNamespace
from concurrent.futures import ThreadPoolExecutor
from bs4 import BeautifulSoup
import pdf_to_xhs_batch as daily
import push_portal_translated_to_wechat_drafts as wx
from wechat_editorial_output import attributed_excerpt
from kc_commentary import enrich_kc_commentary
from datetime import date

def run(item):
    day, prefix = item
    p = next(Path("portal_suite/data/blog_archive", day).glob(prefix+"*.json"))
    row = json.loads(p.read_bytes())
    page = BeautifulSoup(row["content"], "html.parser")
    alltext = [node.get_text("", strip=False).strip() for node in page.find_all(["p","h2","h3","li"])]
    lines = []
    for line in alltext:
        if "人工智能免责声明" in line or "Original report" in line or "撰稿：" in line:
            break
        if "原文译摘" in line:
            line=line.split("原文译摘",1)[-1].strip()
        elif not lines or "KC评论" in line:
            continue
        if line:
            lines.append(line.replace("：公司情况更新",""))
    src = "\n\n".join(lines)
    assert len(src) > 450 and "KC评论" not in src
    with tempfile.TemporaryDirectory() as temp:
        root=Path(temp)/"xhs_notes/dropbox/261207/shard_0"/prefix
        root.mkdir(parents=True)
        (root/"source_mineru.md").write_text(src)
        args=SimpleNamespace(wechat_prompt_chars=26000,wechat_length=1200,model=os.getenv("DEEPSEEK_MODEL") or "deepseek-flash",
            deepseek_base_url="https://api.deepseek.com",deepseek_max_attempts=2)
        st={"source_pdf":row["source_report_name"]}
        daily.generate_wechat_article(root,st["source_pdf"],src,args,st)
        md=(root/"wechat_article.md").read_text()
        receipt=json.loads((root/"kc_commentary.json").read_text()) if (root/"kc_commentary.json").exists() else {}
        assert "**KC解读**" in md
        content,visible,*_ = wx.render_fitted_wechat_html(md,st["wechat_title"],wx.BRAND,{},[],"",wx.BOTTOM_DISCLAIMER,
            "footer.jpg",row["source_report_name"],1200,19500,18000,complete_comments=True,mid_image_url="mid.jpg")
        assert content.count('src="mid.jpg"')==1 and content.count('src="footer.jpg"')==1
        result=dict(title=st["wechat_title"],body=md,digest=wx.digest_from_markdown(md),html=content,visible=visible,
                    evidence={k:receipt.get(k) for k in ("status","retrieved_count","method","question","query","reference","web_quote","report_quote","validation_error","final_validation_error","review_correction","error_type")})
        Path("review",prefix+".json").write_text(json.dumps(result,ensure_ascii=False))
        print("Review rendered",prefix,visible,receipt.get("status"),flush=True)
with ThreadPoolExecutor(max_workers=3) as pool:
    list(pool.map(run,[("20261208","a9cfc5"),("20261204","ae2788"),("20261204","190e52")]))
