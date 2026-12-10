"""Generate one sealed WeChat proof with a single non-thinking Flash response."""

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
from reading_proof_packet import select_indices, source_packet


SOP = Path(__file__).resolve().parents[1] / "prompts/reading_flash.md"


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
        labels.append(f"[[FIG{number}]] {caption}")
        selection.append(dict(id=index, context=caption))
    writer.dump("selection.json", selection)
    writer.dump("meta.json", dict(report=meta["report"], author=meta["author"],
                                  figures=[f"研报原图 {i}" for i in range(1, len(ids) + 1)]))
    (out / "original_excerpt.txt").write_text(raw)

    quota = budget.plan_article(daily_capacity=int(os.environ.get("READING_DAILY_CAPACITY", "50")),
                                max_output_tokens=6500)
    sop = SOP.read_text()
    prefix = writer.headline_prefix(meta["institution"])
    instructions = (sop + "\n本期机构名 " + prefix + "\n报告 " + meta["report"]
                    + "\n资料截止 " + meta["as_of"] + "\n图注（可能带有邻图文字）\n"
                    + "\n".join(labels) + "\n")
    base = budget.estimate_input_tokens(writer.SYSTEM, instructions, image_count=len(paths))
    if quota.max_input_tokens - base < 2200:
        raise ValueError("Insufficient allowance for report text")
    quota.check_request(base, search_calls=1, fetch_calls=1)
    research = search.collect(os.environ["DEEPSEEK_API_KEY"], raw, meta.get("domains", []), meta["as_of"])
    writer.dump("evidence.json", research)
    public = "\n".join(v["date"] + " " + v["title"] + "\n" + v["passage"]
                       for v in research["documents"])
    if public:
        instructions += "参考公司披露\n" + public.encode()[:1100].decode(errors="ignore") + "\n"
    instructions += "原报告节选\n"
    remaining = quota.max_input_tokens - budget.estimate_input_tokens(
        writer.SYSTEM, instructions, image_count=len(paths)
    )
    packet = source_packet(raw, remaining)
    if not packet:
        raise ValueError("No analytical report text within the input allowance")
    prompt = instructions + packet
    estimate = budget.estimate_input_tokens(writer.SYSTEM, prompt, image_count=len(paths))
    quota.check_request(estimate, search_calls=1, fetch_calls=1)
    writer.dump("input.json", dict(kind="mineru", source_chars=len(raw), packet_bytes=len(packet.encode()),
                                   request_upper_tokens=estimate, mapped_candidates=len(candidates),
                                   figures=["mineru"] * len(paths), sop_sha256=hashlib.sha256(sop.encode()).hexdigest()))
    article = writer.call("draft", prompt, paths, fast=True, output_cap=quota.max_output_tokens)
    (out / "article.md").write_text(article)
    receipt = writer.CALLS[-1]
    if "flash" not in receipt["model"].lower() or len(writer.CALLS) != 1:
        raise RuntimeError("Unexpected model or repeated request")
    searches = sum(a == "search" and status == 200 for a, status in research["attempts"])
    fetches = sum(a == "fetch" and status == 200 for a, status in research["attempts"])
    peak = budget.usage_cost_yuan(receipt["usage"], searches=searches, fetches=fetches)
    review = writer.editorial_notes(article)
    writer.dump("decision.json", dict(sha256=receipt["sha256"], review_only=True,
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
