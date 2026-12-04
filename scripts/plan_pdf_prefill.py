"""Plan optional parallel translation against an unchanged Daily PDF plan."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

import portal_translation_shards as shards
import private_workflow_handoff as handoff


MATRIX_LIMIT = 256


def allocate_parts(estimates):
    """Share the matrix fairly. Reports without prefill use the normal renderer."""
    if any(type(value) is not int or value < 1 for value in estimates.values()):
        raise ValueError("Invalid PDF prefill estimate")
    ranked = sorted((n for n in estimates if estimates[n] > 1), key=lambda n: (-estimates[n], n))
    counts = {n: 2 for n in ranked[:MATRIX_LIMIT // 2]}
    while sum(counts.values()) < MATRIX_LIMIT:
        candidates = [n for n in counts if counts[n] < estimates[n]]
        if not candidates:
            break
        number = max(candidates, key=lambda n: estimates[n] / counts[n])
        counts[number] += 1
    return dict(sorted(counts.items()))


def matrix(plan, counts):
    return {"include": [
        {"report": number, "shard": (number - 1) // plan["reports_per_shard"], "part": part, "parts": parts}
        for number, parts in counts.items() for part in range(parts)
    ]}


def pending(plan, indices, by_report, result_prefix):
    limit = plan["selected_count"] if by_report else plan["shard_count"]
    valid = range(1, limit + 1) if by_report else range(limit)
    if indices is None:
        indices = list(valid)
    if (not isinstance(indices, list) or any(type(i) is not int or i not in valid for i in indices)
            or len(set(indices)) != len(indices)):
        raise ValueError("Unexpected PDF prefill selection")
    selected = set(indices)
    prefix = handoff.validate_prefix(result_prefix) if result_prefix else ""
    # This only trims optional work. The renderer still verifies each saved result.
    saved = set(handoff.list_keys(prefix)) if prefix else set()
    for record in plan["reports"]:
        number = record["global_index"]
        index = (number - 1) // plan["reports_per_shard"]
        if (number if by_report else index) not in selected:
            continue
        slot = f"translated_{index}.tar.gz"
        if prefix + slot in saved or f"{prefix}by-report/{number}/{slot}" in saved:
            continue
        yield record


def bundle_key(digest, number):
    if not re.fullmatch("[0-9a-f]{64}", digest) or number < 1:
        raise ValueError("Invalid PDF prefill bundle identity")
    return f"_workflow-cache/report-prefill/v1/{digest}/report-{number}.tar.gz"


def make_bundle(plan, source, root):
    from pdf_line_prefill import prepare_document

    shards.write_json(root / "plan.json", plan)
    report = root / "report"
    report.mkdir()
    for name in ("source_mineru.md", "source_ocr.md", "source_ocr_pages.json"):
        if (source / name).is_file():
            shutil.copyfile(source / name, report / name)
    status = source / "status.json"
    if status.exists():
        data = json.loads(status.read_text(encoding="utf-8"))
        fields = ("source_method", "source_markdown", "source_pdf", "wechat_source_provenance")
        shards.write_json(report / "status.json", {key: data[key] for key in fields if key in data})
    clean = prepare_document(source).encode("utf-8")
    if not clean.strip():
        raise ValueError("Empty prefill document")
    (report / "prefill_clean.md").write_bytes(clean)
    (report / "prefill_clean.sha256").write_text(hashlib.sha256(clean).hexdigest(), encoding="ascii")


def publish_bundle(plan, number, source, client, bucket):
    key = bundle_key(plan["plan_sha256"], number)
    with TemporaryDirectory() as temp:
        root = Path(temp) / "bundle"
        make_bundle(plan, source, root)
        archive = Path(temp) / "bundle.tar.gz"
        _, _, digest = handoff.create_archive(root, archive)
        try:
            with archive.open("rb") as stream:
                client.put_object(Bucket=bucket, Key=key, Body=stream, IfNoneMatch="*",
                                  ContentType="application/gzip", Metadata={"sha256": digest})
        except Exception as exc:
            code = getattr(exc, "response", {}).get("Error", {}).get("Code")
            if code not in {"409", "412", "ConditionalRequestConflict", "PreconditionFailed"}:
                raise
            # Archive timestamps can differ. Compare the actual files on retry or concurrent creation.
            existing = Path(temp) / "existing"
            handoff.download_directory(key, existing, client=client, bucket=bucket)
            for path in handoff.iter_handoff_files(root):
                if shards.digest(existing / path.relative_to(root)) != shards.digest(path):
                    raise ValueError("Existing PDF prefill input differs from this plan") from None


def restore(plan_path, date_dir, digest, number):
    with TemporaryDirectory() as temp:
        root = Path(temp)
        handoff.download_directory(bundle_key(digest, number), root)
        plan = shards.load_plan(root / "plan.json")
        if plan["plan_sha256"] != digest or number > plan["selected_count"] or plan["date_folder"] != date_dir.name:
            raise ValueError("Unexpected PDF prefill plan")
        record = plan["reports"][number - 1]
        staged = root / date_dir.name
        source = staged / record["relative_dir"]
        source.parent.mkdir(parents=True)
        (root / "report").rename(source)
        shards.selected_report(plan, record, staged)
        if shards.digest(source / "prefill_clean.md") != (source / "prefill_clean.sha256").read_text().strip():
            raise ValueError("PDF prefill text checksum mismatch")
        destination = date_dir / record["relative_dir"]
        shutil.copytree(source, destination)
        shards.write_json(plan_path, plan)


def plan_prefill(plan, date_dir, source_prefix, result_prefix, indices, by_report):
    from pdf_line_prefill import estimate_parts

    records = list(pending(plan, indices, by_report, result_prefix))
    with TemporaryDirectory() as temp:
        if source_prefix:
            prefix = handoff.validate_prefix(source_prefix)
            if plan.get("source_prefix") and prefix.rstrip("/") != plan["source_prefix"]:
                raise ValueError("Translation source prefix changed after planning")
            date_dir = Path(temp) / "xhs_notes" / "dropbox" / plan["date_folder"]
            for group in sorted({Path(row["relative_dir"]).parts[0] for row in records}):
                handoff.download_directory(f"{prefix}{group}.tar.gz", date_dir / group)
        sources = dict(shards.selected_report(plan, row, date_dir) for row in records)
        counts = allocate_parts({number: estimate_parts(path) for number, path in sources.items()})
        if counts:
            client, bucket = handoff.build_r2_client(), handoff.r2_bucket()
            for number in counts:
                publish_bundle(plan, number, sources[number], client, bucket)
        return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    prepare = commands.add_parser("plan")
    prepare.add_argument("--plan", required=True, type=Path)
    source = prepare.add_mutually_exclusive_group(required=True)
    source.add_argument("--date-dir", type=Path)
    source.add_argument("--source-prefix")
    prepare.add_argument("--result-prefix")
    prepare.add_argument("--indices", type=json.loads)
    prepare.add_argument("--by-report", action="store_true")
    download = commands.add_parser("restore")
    download.add_argument("--plan", required=True, type=Path)
    download.add_argument("--date-dir", required=True, type=Path)
    download.add_argument("--plan-sha256", required=True)
    download.add_argument("--report", type=int, required=True)
    args = parser.parse_args()
    if args.command == "restore":
        restore(args.plan, args.date_dir, args.plan_sha256, args.report)
        return
    plan = shards.load_plan(args.plan)
    counts = plan_prefill(plan, args.date_dir, args.source_prefix, args.result_prefix, args.indices, args.by_report)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
        print(f"plan_sha256={plan['plan_sha256']}", file=output)
        print("prefill_matrix=" + json.dumps(matrix(plan, counts), separators=(",", ":")), file=output)
        print("prefill_counts=" + json.dumps(counts, separators=(",", ":")), file=output)


if __name__ == "__main__":
    main()
