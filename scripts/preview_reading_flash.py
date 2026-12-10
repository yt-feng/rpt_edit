"""Generate one sealed WeChat proof with a single Flash response."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re

import preview_readings_once as writer
import reading_proof_budget as budget
import reading_proof_flash_search as search
import reading_proof_mineru as mineru
from reading_proof_packet import named_decisions, select_indices, source_packet
from reading_flash_format import to_markdown


SOP = Path(__file__).resolve().parents[1] / "prompts/reading_flash.md"


def article_format(count):
    string = {"type": "string"}
    paragraphs = {"type": "array", "items": string}
    def record(fields):
        return dict(type="object", properties=fields, required=list(fields), additionalProperties=False)
    section = record(dict(heading=string, paragraphs=paragraphs))
    placements = dict(type="array", items={"type": "integer"}, minItems=count, maxItems=count)
    return dict(type="json_schema", name="wechat_article", strict=True, schema=record(dict(
        figure_sections=placements, title=string, opening=paragraphs, sections=dict(type="array", items=section))))


def run(root, meta):
    out = writer.OUT
    out.mkdir(exist_ok=True)
    raw, candidates = mineru.load(root)
    ids = select_indices(candidates, min(3, meta.get("figure_count", 3)))
    if not ids:
        raise ValueError("No eligible report figures")
    paths = []
    labels = []
    selection = []
    for number, index in enumerate(ids, 1):
        item = candidates[index]
        dest = out / f"chart{number}.png"
        mineru.export_png(item["path"], dest)
        paths.append(dest)
        caption = re.sub(r"(?:[a-f0-9]{32,}|!\[[^\]]*\]\([^)]*\))", "", item["context"]).strip()[:420]
        labels.append(f"附件{number} {caption}")
        selection.append(dict(id=index, context=caption))
    writer.dump("selection.json", selection)
    writer.dump("meta.json", dict(report=meta["report"], author=meta["author"],
                                  figures=[f"研报原图 {i}" for i in range(1, len(ids) + 1)]))
    (out / "original_excerpt.txt").write_text(raw)

    quota = budget.plan_article(daily_capacity=int(os.environ.get("READING_DAILY_CAPACITY", "50")),
                                max_output_tokens=5500)
    sop = SOP.read_text()
    prefix = writer.headline_prefix(meta["institution"])
    fmt = article_format(len(paths))
    schema_bytes = json.dumps(fmt, ensure_ascii=False)
    schema = """
仅返回一份 JSON，不写 Markdown 标题或图片标记。结构为
{"title":"机构名：完整标题","opening":["导语第一段","导语第二段"],"sections":[{"heading":"本节标题","paragraphs":["完整的一段","完整的另一段"]}],"figure_sections":[2,4,5]}。
示例只说明结构。sections 按实际文章写足。figure_sections 按附件顺序，每张填一个已写出的节号（第1节记作1，导语不计），尽量分属不同节。程序会自动插图，正文只写文章，不写图号、图注、附件、占位符或编校笔记。
"""
    instructions = (sop + schema + "\n本期机构名 " + prefix + "\n报告 " + meta["report"]
                    + "\n资料截止 " + meta["as_of"] + "\n图注（可能带有邻图文字）\n"
                    + "\n".join(labels) + "\n")
    base = budget.estimate_input_tokens(writer.SYSTEM, instructions, schema_bytes, image_count=len(paths))
    if quota.max_input_tokens - base < 2200:
        raise ValueError("Insufficient allowance for report text")
    quota.check_request(base, search_calls=1, fetch_calls=1)
    research = search.collect(os.environ["DEEPSEEK_API_KEY"], raw, meta.get("domains", []), meta["as_of"])
    writer.dump("evidence.json", research)
    public = "\n".join(v["date"] + " " + v["title"] + "\n" + v["passage"]
                       for v in research["documents"])
    if public:
        instructions += "参考公司披露\n" + public.encode()[:1100].decode(errors="ignore") + "\n"
    anchors = named_decisions(raw)
    if anchors:
        instructions += "原文具名公司、预测与估值调整（按原节归属）\n" + anchors + "\n"
    instructions += "原报告节选\n"
    finish = """
交稿时保留最强的一条主线。本期若有具名预测调整，优先从同家公司两个意外并存的变化中拟题，把产量、价格、盈利或目标价写成有主语的完整判断。供应商对大客户的预期、尚在申请的交易、带上限的备产规划放在正文归给原说话的人。小标题有个自检：只读它会不会把一项业务的订单跌幅理解成整家公司？会就补上业务名称。一句话里利润预测的修订幅度和单价的同比跌幅不能互证。末段可以收在分部估值里最出乎意料的一笔钱；不总结读法，不对读者说应该怎样。不保留行文中的自我更正、半句英文或校稿口吻。"""
    remaining = quota.max_input_tokens - budget.estimate_input_tokens(
        writer.SYSTEM, instructions + finish, schema_bytes, image_count=len(paths)
    )
    packet = source_packet(raw, remaining)
    if not packet:
        raise ValueError("No analytical report text within the input allowance")
    prompt = instructions + packet + finish
    estimate = budget.estimate_input_tokens(writer.SYSTEM, prompt, schema_bytes, image_count=len(paths))
    quota.check_request(estimate, search_calls=1, fetch_calls=1)
    writer.dump("input.json", dict(kind="mineru", source_chars=len(raw), packet_bytes=len(packet.encode()),
                                   request_upper_tokens=estimate, mapped_candidates=len(candidates),
                                   figures=["mineru"] * len(paths), sop_sha256=hashlib.sha256(sop.encode()).hexdigest()))
    response = writer.call("draft", prompt, paths, fast=True, output_cap=quota.max_output_tokens,
                           response_format=fmt)
    article = to_markdown(response, len(paths), captions=[item["context"] for item in selection])
    (out / "article.md").write_text(article)
    receipt = writer.CALLS[-1]
    if "flash" not in receipt["model"].lower() or len(writer.CALLS) != 1:
        raise RuntimeError("Unexpected model or repeated request")
    searches = sum(a == "search" and status == 200 for a, status in research["attempts"])
    fetches = sum(a == "fetch" and status == 200 for a, status in research["attempts"])
    peak = budget.usage_cost_yuan(receipt["usage"], searches=searches, fetches=fetches)
    review = writer.editorial_notes(article)
    writer.dump("decision.json", dict(sha256=hashlib.sha256(article.encode()).hexdigest(), review_only=True,
                format="flash-json-v2", figure_count=len(paths),
                automatic_rewrites=0, copyedit=dict(status="disabled"), editorial_notes=review,
                format_issues=writer.issues(article, len(ids), prefix)))
    usage = receipt["usage"]
    result = dict(model_calls=1, pro_calls=0, tool_attempts=len(research["attempts"]),
                  input_tokens=usage["input_tokens"], output_tokens=usage["output_tokens"],
                  peak_cny=str(peak), article_ceiling_cny=str(quota.max_cost_yuan))
    writer.dump("usage.json", result)
    print(json.dumps(result), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--mineru", type=Path, required=True)
    parser.add_argument("--metadata", type=Path, required=True)
    args = parser.parse_args()
    run(args.mineru, json.loads(args.metadata.read_text()))
