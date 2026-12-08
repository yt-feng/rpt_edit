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
        query,focus = {
            "a9cfc5": ("IEA lithium demand battery storage prices", "追一笔电池订单，区分生产用料与额外备货。一个月只适用于化学品，不能推及正极材料。查到全球需求时只作为背景，不得证明企业库存。"),
            "ae2788": ("United States business AI adoption firm size Census survey", "从开放权重模型采用率与实际用量切入，解释为什么两个比例不同。外部调查若只是有无使用，不等于用量和收入。"),
            "190e52": ("SEMI global semiconductor equipment sales China", "市场给的估值倍数和企业未来盈利是两件事。基准为2550亿美元，中间情景为2020亿美元。不要混淆公司收入和行业设备支出。")
        }[prefix]
        (root/"kc_editor_notes.md").write_text("公开检索词："+query+"\n"+focus)
        st={"source_pdf":row["source_report_name"]}
        original_write = daily.safe_generate_text
        # Bind the editorial direction per thread before the normal title and research stages.
        def compose(body, *pos, **kw):
            draft = original_write(body, *pos, **kw)
            return original_write("你是出版前的中文主编。对照下面的研报材料，重写这篇微信稿，最多600个字，六个自然段，每段两三句话。只讲透一个问题。首行保留# 机构：题目。用两组具体数字开篇，重要解释用一个日常动作讲清楚。直接以能在报告中核对的细节结束。删掉所有提纲腔、套话、证券代码、评级、会议名单。凡是与原材料冲突的数字、主语、情景、因果、时间都纠正或删除。只输出稿件，不增加外部资料或KC评论。编辑方向仅用于选题，需用材料核实。\n"+focus+"\n素材\n"+src+"\n待改草稿\n"+draft,*pos,**kw)
        from wechat_editorial_output import reading_prompt, KC_READER
        from institution_names import infer_institution_name
        bank=infer_institution_name(st["source_pdf"])
        draft=compose(reading_prompt(src,st["source_pdf"],bank,1200),args,"WeChat article",temperature=0.3,system_content=KC_READER)
        draft=attributed_excerpt(draft,bank,reading=True)
        draft,_=daily.sanitize_wechat_stock_language(draft)
        draft,_=daily.sanitize_wechat_article_markdown(draft)
        st["wechat_title"]=draft.splitlines()[0].lstrip("# ")
        revised=enrich_kc_commentary(draft, source_text=src,source_title=st["source_pdf"],institution=bank,report_dir=root,
            api_key=os.environ["DEEPSEEK_API_KEY"],base_url=args.deepseek_base_url,model=args.model,edition_date=date(2026,12,8))
        (root/"wechat_article.md").write_text(revised)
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
