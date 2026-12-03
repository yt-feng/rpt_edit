"""Collect complete PDF shards and individually resumed reports under one frozen plan."""
from __future__ import annotations

import json
import shutil
from pathlib import Path
from tempfile import TemporaryDirectory

import portal_translation_shards as shards
import replay_report_translation_shards as replay


def _collect_reports(plan, index, prefix, destination, client, bucket):
    relative = Path("portal_translated_reports") / plan["date_folder"]
    summary_name = f"translation_shard_{index}.json"
    log_path = Path("translation_shard_logs") / f"shard_{index}.log"
    (destination / relative).mkdir(parents=True, exist_ok=True)
    (destination / log_path).parent.mkdir(exist_ok=True)
    reports = []
    with (destination / log_path).open("w", encoding="utf-8") as log:
        for record in shards.shard_records(plan, index):
            number = record["global_index"]
            part = destination / f"part_{number}"
            if not replay.restore_completed_slot(
                plan, index, f"{prefix}/by-report/{number}", part,
                client=client, bucket=bucket, global_index=number,
            ):
                return False
            summary = json.loads((part / relative / summary_name).read_text(encoding="utf-8"))
            report, = summary["reports"]
            name = Path(report["output_dir"]).name
            (part / relative / name).rename(destination / relative / name)
            reports.append(report)
            log.write(f"\n--- Report {number} ---\n")
            if (part / log_path).is_file():
                with (part / log_path).open(encoding="utf-8", errors="replace") as source:
                    shutil.copyfileobj(source, log)
    shards.write_json(destination / relative / summary_name, {
        "plan_sha256": plan["plan_sha256"], "successful_count": len(reports),
        "reports": reports, "failures": [],
    })
    return True


def merge_available(plan: dict, prefix: str, output_root: Path) -> dict | None:
    """Return None only for missing inputs. Invalid packages must fail verification."""
    client, bucket = replay.build_r2_client(), replay.r2_bucket()
    with TemporaryDirectory() as temp:
        root = Path(temp)
        for index in range(plan["shard_count"]):
            destination = root / f"shard_{index}"
            if replay.restore_completed_slot(plan, index, prefix, destination, client=client, bucket=bucket):
                continue
            if not _collect_reports(plan, index, prefix, destination, client, bucket):
                return None
        return shards.merge_shards(plan, root, output_root)
