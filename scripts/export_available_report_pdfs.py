#!/usr/bin/env python3
"""Export verified PDFs from one article recovery without modifying its delivery."""
import argparse
import json
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory

import portal_translation_shards as shards
import replay_report_translation_shards as replay


def copy_reports(root, date, index, output):
    directory = root / "portal_translated_reports" / date
    summary = json.loads((directory / f"translation_shard_{index}.json").read_text(encoding="utf-8"))
    for row in summary["reports"]:
        number = row["global_index"]
        folder = directory / Path(row["output_dir"]).name
        status = json.loads((folder / "translation_status.json").read_text(encoding="utf-8"))
        source = folder / status["pdf"]
        digest = shards.digest(source)
        with source.open("rb") as stream:
            if stream.read(5) != b"%PDF-" or status.get("translated_pdf_sha256", digest) != digest:
                raise ValueError(f"Invalid PDF or checksum for report {number}")
        retained = status["untranslated_unit_count"]
        if type(retained) is not int or retained != len(status["translation_fallbacks"]):
            raise ValueError(f"Inconsistent translation receipt for report {number}")
        title = status.get("title") or folder.name.split("-", 1)[1]
        title = re.sub(r'[\x00-\x1f"<>:/\\|?*]+', " ", title)
        title = " ".join(title.split())[:55].strip(" .") or "Report"
        filename = f"{number:02d}-{title}.pdf"
        shutil.copyfile(source, output / filename)
        yield {"global_index": number, "filename": filename, "sha256": digest,
               "untranslated_unit_count": retained}


def export(source_run_id, date_folder, article_recovery_run_id, plan_sha256, output_root):
    base, _ = replay.coordinates(source_run_id, date_folder, "0")
    if not re.fullmatch(r"[1-9][0-9]*", article_recovery_run_id) or not re.fullmatch(r"[0-9a-f]{64}", plan_sha256):
        raise ValueError("Specify the exact article recovery run and plan checksum")
    prefix = f"{base}/article-recovery-{article_recovery_run_id}"
    if output_root.exists() and any(output_root.iterdir()):
        raise FileExistsError("Use a new or empty snapshot directory")
    output_root.parent.mkdir(parents=True, exist_ok=True)
    client, bucket = replay.build_r2_client(), replay.r2_bucket()
    with TemporaryDirectory(dir=output_root.parent) as temporary:
        root = Path(temporary)
        replay.download_directory(prefix + "/translation-plan.tar.gz", root / "plan", client=client, bucket=bucket)
        plan = shards.load_plan(root / "plan" / "plan.json")
        if plan["date_folder"] != date_folder or plan["plan_sha256"] != plan_sha256:
            raise ValueError("Recovery date or plan checksum mismatch")
        output = root / "snapshot"
        output.mkdir()
        reports, missing = [], []
        for index in range(plan["shard_count"]):
            with TemporaryDirectory(dir=root) as slot:
                if replay.restore_completed_slot(plan, index, prefix, Path(slot), client=client, bucket=bucket):
                    reports.extend(copy_reports(Path(slot), date_folder, index, output))
                    continue
            for record in shards.shard_records(plan, index):
                number = record["global_index"]
                with TemporaryDirectory(dir=root) as slot:
                    if replay.restore_completed_slot(plan, index, f"{prefix}/by-report/{number}", Path(slot),
                                                     client=client, bucket=bucket, global_index=number):
                        reports.extend(copy_reports(Path(slot), date_folder, index, output))
                    else:
                        missing.append(number)
        reports.sort(key=lambda row: row["global_index"])
        snapshot = {"source_run_id": source_run_id, "date_folder": date_folder,
                    "article_recovery_run_id": article_recovery_run_id, "plan_sha256": plan_sha256,
                    "selected_count": plan["selected_count"], "missing": missing, "reports": reports}
        shards.write_json(output / "snapshot.json", snapshot)
        output.rename(output_root)
        return snapshot


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-run-id", required=True)
    parser.add_argument("--date-folder", required=True)
    parser.add_argument("--article-recovery-run-id", required=True)
    parser.add_argument("--plan-sha256", required=True)
    parser.add_argument("--output-root", type=Path, required=True)
    snapshot = export(**vars(parser.parse_args()))
    print(f"Exported {len(snapshot['reports'])} PDFs. Missing indices: {snapshot['missing']}")


if __name__ == "__main__":
    main()
