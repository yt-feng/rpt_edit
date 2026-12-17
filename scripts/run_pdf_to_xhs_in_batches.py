#!/usr/bin/env python3
"""Run pdf_to_xhs_batch.py in smaller chunks.

This wrapper is useful when an input folder contains many PDFs. MinerU batch upload
can return non-standard responses or hit service limits when too many files are
submitted at once. The wrapper can also process a deterministic shard so GitHub
Actions can run many shards in parallel.

It also skips completed PDFs by default. The source must have either an eligible
article or a validated editorial exclusion before the report can be reused.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

from wechat_generation_result import eligible_existing_article, valid_wechat_skip

PDFRecord = tuple[int, Path]
CHART_SOURCE_MARKERS = {"source_mineru.md", "status.json"}


def log(message: str) -> None:
    print(message, flush=True)


def as_bool(value: str | bool) -> bool:
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"1", "true", "yes", "y", "on"}


def slug(value: str) -> str:
    value = Path(value).name
    value = re.sub(r"\.pdf$", "", value, flags=re.IGNORECASE)
    value = re.sub(r"[^A-Za-z0-9._-]+", "-", value).strip("-._")
    return value[:80] or "report"


def find_pdfs(input_dir: Path, output_dir: Path) -> list[Path]:
    output_resolved = output_dir.resolve()
    return sorted(
        p for p in input_dir.rglob("*.pdf")
        if p.is_file() and output_resolved not in p.resolve().parents
    )


def apply_shard_filter(pdfs: list[Path], args: argparse.Namespace) -> list[Path]:
    max_total = int(args.max_total_reports)
    if max_total > 0:
        pdfs = pdfs[:max_total]

    shard_index = int(args.shard_index)
    shard_count = int(args.shard_count)
    max_per_shard = int(args.max_reports_per_shard)
    if shard_count <= 1:
        return pdfs[:max_per_shard] if max_per_shard > 0 else pdfs
    if shard_index < 0 or shard_index >= shard_count:
        raise RuntimeError(f"Invalid shard_index={shard_index}; shard_count={shard_count}")

    if max_per_shard > 0:
        start = shard_index * max_per_shard
        end = start + max_per_shard
        return pdfs[start:end]

    return [pdf for idx, pdf in enumerate(pdfs) if idx % shard_count == shard_index]


def unique_batch_name(pdf: Path, index: int) -> str:
    safe = "".join(ch if ch.isalnum() or ch in "._-()[] " else "-" for ch in pdf.name).strip()
    return f"{index:04d}-{safe or 'report.pdf'}"


def expected_item_dir(output_dir: Path, pdf: Path, index: int) -> Path:
    return output_dir / slug(unique_batch_name(pdf, index))


def is_already_converted(item_dir: Path, *, chart_source_only: bool = False, generate_xhs: bool = False) -> bool:
    if chart_source_only and ((item_dir / "source_ocr.md").exists() or (item_dir / "source_ocr.md").is_symlink()):
        from report_extraction_source import resolve_extraction_source
        source = resolve_extraction_source(item_dir)
        status = json.loads((item_dir / "status.json").read_bytes())
        return source.method == "ocr" and status.get("chart_source_only") is True and not status.get("error")
    required = CHART_SOURCE_MARKERS if chart_source_only else {"source_mineru.md"}
    if generate_xhs and not chart_source_only:
        required = {*required, "note.md"}
    if not item_dir.is_dir() or not all((item_dir / name).exists() for name in required):
        return False
    if not chart_source_only:
        return eligible_existing_article(item_dir) or valid_wechat_skip(item_dir)
    try:
        status = json.loads((item_dir / "status.json").read_bytes())
    except (OSError, ValueError):
        return False
    return isinstance(status, dict) and not status.get("error")


def count_generated_report_dirs(output_dir: Path, *, chart_source_only: bool = False, generate_xhs: bool = False) -> int:
    if not output_dir.exists():
        return 0
    if chart_source_only:
        return sum(is_already_converted(path, chart_source_only=True)
                   for path in output_dir.iterdir() if path.is_dir())
    return sum(is_already_converted(path, generate_xhs=generate_xhs)
               for path in output_dir.iterdir() if path.is_dir())


def split_existing(
    records: list[PDFRecord],
    output_dir: Path,
    skip_existing: bool,
    *,
    chart_source_only: bool = False,
    generate_xhs: bool = False,
) -> tuple[list[PDFRecord], list[dict[str, str]]]:
    if not skip_existing:
        return records, []
    todo: list[PDFRecord] = []
    skipped: list[dict[str, str]] = []
    for index, pdf in records:
        item_dir = expected_item_dir(output_dir, pdf, index)
        if is_already_converted(item_dir, chart_source_only=chart_source_only, generate_xhs=generate_xhs):
            log(f"Skipping already converted PDF: {pdf.name} -> {item_dir}")
            skipped.append({"source": str(pdf), "expected_item_dir": str(item_dir), "reason": "already_converted"})
        else:
            todo.append((index, pdf))
    return todo, skipped


def copy_batch_to_temp(batch: list[PDFRecord], tmp_input: Path) -> list[dict[str, str]]:
    copied = []
    tmp_input.mkdir(parents=True, exist_ok=True)
    for stable_index, pdf in batch:
        target = tmp_input / unique_batch_name(pdf, stable_index)
        shutil.copy2(pdf, target)
        copied.append({"source": str(pdf), "batch_file": str(target), "stable_index": str(stable_index)})
    return copied


def build_child_command(args: argparse.Namespace, tmp_input: Path, source_map: Path | None = None) -> list[str]:
    cmd = [
        sys.executable,
        "scripts/pdf_to_xhs_batch.py",
        "--input-dir", str(tmp_input),
        "--output-dir", args.output_dir,
        "--prompt-template", args.prompt_template,
        "--wechat-prompt-template", args.wechat_prompt_template,
        "--model", args.model,
        "--deepseek-base-url", args.deepseek_base_url,
        "--deepseek-max-attempts", str(args.deepseek_max_attempts),
        "--deepseek-retry-base-seconds", str(args.deepseek_retry_base_seconds),
        "--deepseek-retry-max-seconds", str(args.deepseek_retry_max_seconds),
        "--mineru-model", args.mineru_model,
        "--language", args.language,
        "--ocr", args.ocr,
        "--length", str(args.length),
        "--wechat-length", str(args.wechat_length),
        "--community-cta", args.community_cta,
        "--max-images", str(args.max_images),
        "--poll-timeout", str(args.poll_timeout),
        "--poll-interval", str(args.poll_interval),
        "--mineru-retries", str(args.mineru_retries),
        "--mineru-no-progress-timeout", str(args.mineru_no_progress_timeout),
        "--watermark", args.watermark,
    ]
    if source_map is not None:
        cmd.extend(["--mineru-source-map", str(source_map)])
    if not args.wechat_title_refine:
        cmd.append("--no-wechat-title-refine")
    if args.chart_source_only:
        cmd.append("--chart-source-only")
    if getattr(args, "keep_mineru_raw", False):
        cmd.append("--keep-mineru-raw")
    if getattr(args, "generate_xhs", False):
        cmd.append("--generate-xhs")
    if getattr(args, "institution_ocr_fallback", False):
        cmd.append("--institution-ocr-fallback")
    return cmd


def run_batch(batch_index: int, batch: list[PDFRecord], args: argparse.Namespace) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix=f"pdf_batch_{batch_index:03d}_") as tmp:
        tmp_input = Path(tmp) / "pdfs"
        copied = copy_batch_to_temp(batch, tmp_input)
        log(f"Running batch {batch_index}: {len(batch)} PDFs")
        root = Path(args.input_dir).resolve()
        bindings = {}
        for item in copied:
            source = Path(item["source"])
            if source.is_symlink() or root not in source.resolve().parents:
                raise RuntimeError("PDF escapes frozen input directory")
            target = Path(item["batch_file"])
            raw = target.read_bytes()
            if raw != source.read_bytes():
                raise RuntimeError("PDF changed while freezing batch input")
            original_name = getattr(args, '_institution_source_names', {}).get(str(source.resolve()), source.relative_to(root).as_posix())
            bindings[target.name] = {"source": original_name,
                "size": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
        source_map = Path(tmp) / "mineru-source-map.json"
        source_map.write_text(json.dumps({"schema": 1, "files": bindings}), encoding="utf-8")
        cmd = build_child_command(args, tmp_input, source_map)
        outcome_path = Path(tmp) / "provider-outcome.json"
        cmd.extend(["--provider-outcome-path", str(outcome_path)])
        ocr_inventory_path = Path(tmp) / "ocr-fallback-inventory.json"
        if getattr(args, "institution_ocr_fallback", False):
            cmd.extend(["--ocr-fallback-inventory-path", str(ocr_inventory_path)])
        result, poll_attempts = run_pending_task_attempts(
            cmd, outcome_path,
            attempts=getattr(args, 'pending_task_attempts', 1),
            delay=getattr(args, 'pending_task_retry_delay', 60),
            deadline=getattr(args, '_extraction_deadline', None),
        )
        provider_category = ""
        deferred_sources = 0
        if outcome_path.is_file():
            outcome = json.loads(outcome_path.read_text())
            if outcome == {"schema": 1, "category": "mineru_unavailable"}:
                provider_category = "mineru_unavailable"
            elif (set(outcome) == {'schema', 'category', 'deferred_sources'} and outcome['schema'] == 1
                  and outcome['category'] == 'institution_dependencies_deferred'
                  and type(outcome['deferred_sources']) is int and 0 <= outcome['deferred_sources'] <= len(batch)
                  and os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1' and result.returncode == 0):
                deferred_sources = outcome['deferred_sources']
        ocr_recovery = None
        returncode = result.returncode
        if (getattr(args, "institution_ocr_fallback", False) and returncode != 0
                and provider_category == "mineru_unavailable" and ocr_inventory_path.is_file()):
            from institution_ocr_fallback import recover_batch
            if getattr(args, '_institution_ocr_deadline', None) is None:
                args._institution_ocr_deadline = time.monotonic() + 1800
            ocr_recovery = recover_batch(json.loads(ocr_inventory_path.read_bytes()), bindings,
                                         tmp_input, Path(args.output_dir), deadline=args._institution_ocr_deadline)
            deferred_sources = ocr_recovery["deferred_sources"]
            returncode = result.returncode if ocr_recovery["failed_reports"] else 0
            log(f"Original PDF OCR continuation: {ocr_recovery['ocr_reports']} OCR, "
                f"{ocr_recovery['reused_reports']} verified existing, {ocr_recovery['failed_reports']} failed.")
        return {
            "batch_index": batch_index,
            "pdf_count": len(batch),
            "files": copied,
            "returncode": returncode,
            "status": "ok" if returncode == 0 else "failed",
            "provider_failure_category": provider_category,
            "deferred_sources": deferred_sources,
            "pending_task_attempts": poll_attempts,
            **({"mineru_returncode": result.returncode, "ocr_fallback": ocr_recovery} if ocr_recovery else {}),
        }


def run_pending_task_attempts(cmd, outcome_path, *, attempts=1, delay=60, deadline=None):
    """Resume only an accepted pending task, using the same frozen input map.

    Exit 75 is emitted before result generation when the full original MinerU
    inventory is still pending. Every continuation forbids new submissions;
    terminal, transport, authentication and generation failures stop immediately.
    """
    if type(attempts) is not int or not 1 <= attempts <= 3:
        raise ValueError('Pending task attempts must be between one and three')
    if type(delay) is not int or not 0 <= delay <= 600:
        raise ValueError('Pending task retry delay must be between zero and 600 seconds')
    # Never accept a prior invocation's receipt. After a completed pending
    # attempt below, however, preserve its proved provider-only result if the
    # shared budget prevents starting another child: OCR still needs that proof.
    outcome_path.unlink(missing_ok=True)
    for attempt in range(1, attempts + 1):
        remaining = None if deadline is None else deadline - time.monotonic()
        if remaining is not None and remaining <= 0:
            log('Extraction time budget exhausted; no additional task started.')
            return subprocess.CompletedProcess(cmd, 75), attempt - 1
        outcome_path.unlink(missing_ok=True)
        environment = os.environ.copy()
        if attempt > 1:
            environment['MINERU_FORBID_NEW_SUBMISSIONS'] = '1'
        child = list(cmd)
        if remaining is not None and '--poll-timeout' in child:
            index = child.index('--poll-timeout') + 1
            child[index] = str(min(int(child[index]), max(1, int(remaining) - 5)))
        try:
            result = subprocess.run(child, text=True, env=environment,
                                    **({'timeout': remaining} if remaining is not None else {}))
        except subprocess.TimeoutExpired:
            outcome_path.unlink(missing_ok=True)
            log('Extraction time budget exhausted; saved work retained without downstream publication.')
            return subprocess.CompletedProcess(cmd, 75), attempt
        if result.returncode != 75 or attempt == attempts:
            return result, attempt
        try:
            outcome = json.loads(outcome_path.read_text())
        except (OSError, ValueError):
            return result, attempt
        if outcome != {'schema': 1, 'category': 'mineru_unavailable'}:
            return result, attempt
        log(f'MinerU task still pending; continuing accepted task {attempt + 1}/{attempts} after {delay}s (new submissions forbidden).')
        time.sleep(delay if deadline is None else min(delay, max(0, deadline - time.monotonic())))


def write_summary(output_dir: Path, payload: dict[str, Any]) -> None:
    summary_path = output_dir / "batch_run_summary.json"
    summary_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    if os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1':
        output = os.environ.get('GITHUB_OUTPUT')
        if output:
            with open(output, 'a') as stream:
                stream.write(f"generated_report_count={payload.get('generated_report_count', 0)}\n")
                stream.write(f"deferred_source_count={payload.get('deferred_sources', 0)}\n")
        summary = os.environ.get('GITHUB_STEP_SUMMARY')
        if summary:
            with open(summary, 'a') as stream:
                stream.write(f"Institution reports: generated **{payload.get('generated_report_count', 0)}**, "
                    f"dependency-held **{payload.get('deferred_sources', 0)}**. "
                    "Held sources remain pending and are not published.\n")


def write_empty_summary(output_dir: Path, input_dir: Path, args: argparse.Namespace, total_pdf_count: int, skipped: list[dict[str, str]] | None = None) -> None:
    write_summary(output_dir, {
        "input_dir": str(input_dir),
        "total_pdf_count_before_shard": total_pdf_count,
        "pdf_count": 0,
        "generated_report_count": 0,
        "batch_size": int(args.batch_size),
        "shard_index": int(args.shard_index),
        "shard_count": int(args.shard_count),
        "max_reports_per_shard": int(args.max_reports_per_shard),
        "max_total_reports": int(args.max_total_reports),
        "skip_existing": as_bool(args.skip_existing),
        "chart_source_only": bool(args.chart_source_only),
        "skipped_existing_count": len(skipped or []),
        "skipped_existing": skipped or [],
        "failures": 0,
        "batches": [],
        "status": "empty_or_all_skipped",
    })


def main() -> int:
    parser = argparse.ArgumentParser(description="Run PDF-to-XHS workflow in smaller PDF batches.")
    parser.add_argument("--input-dir", required=True)
    parser.add_argument("--output-dir", required=True)
    parser.add_argument("--batch-size", type=int, default=5)
    parser.add_argument("--continue-on-batch-error", default="true")
    parser.add_argument("--shard-index", type=int, default=0)
    parser.add_argument("--shard-count", type=int, default=1)
    parser.add_argument("--max-reports-per-shard", type=int, default=0)
    parser.add_argument("--max-total-reports", type=int, default=0)
    parser.add_argument("--skip-existing", default="true")
    parser.add_argument(
        "--chart-source-only",
        action="store_true",
        help="Retain only MinerU source markdown and source chart images.",
    )
    parser.add_argument("--keep-mineru-raw", action="store_true", help="Retain source image paths for a later report rendering step.")

    parser.add_argument("--prompt-template", default="prompts/xhs_report_note_prompt.md")
    parser.add_argument("--generate-xhs", action="store_true", help="Opt in to optional Xiaohongshu copy generation.")
    parser.add_argument("--wechat-prompt-template", default="prompts/wechat_report_article_prompt.md")
    parser.add_argument("--model", default=os.getenv("DEEPSEEK_MODEL", "deepseek-flash"))
    parser.add_argument("--deepseek-base-url", default=os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com"))
    parser.add_argument("--deepseek-max-attempts", type=int, default=int(os.getenv("DEEPSEEK_MAX_ATTEMPTS", "4")))
    parser.add_argument("--deepseek-retry-base-seconds", type=float, default=float(os.getenv("DEEPSEEK_RETRY_BASE_SECONDS", "4")))
    parser.add_argument("--deepseek-retry-max-seconds", type=float, default=float(os.getenv("DEEPSEEK_RETRY_MAX_SECONDS", "45")))
    parser.add_argument("--mineru-model", default="vlm")
    parser.add_argument("--language", default="en")
    parser.add_argument("--ocr", default="true")
    parser.add_argument("--length", type=int, default=1000)
    parser.add_argument("--wechat-length", type=int, default=1200)
    parser.add_argument(
        "--community-cta",
        default=(
            "更新信息参见portal.example.invalid"
        ),
    )
    parser.add_argument("--no-wechat-title-refine", dest="wechat_title_refine", action="store_false",
                        help="Skip the extra DeepSeek title-candidate pass in child batches.")
    parser.set_defaults(wechat_title_refine=True)
    parser.add_argument("--max-images", type=int, default=8)
    parser.add_argument("--poll-timeout", type=int, default=3600)
    parser.add_argument("--poll-interval", type=int, default=15)
    parser.add_argument("--mineru-retries", type=int, default=1)
    parser.add_argument("--mineru-no-progress-timeout", type=int, default=600)
    parser.add_argument("--pending-task-attempts", type=int, default=1,
                        help="Bounded pending-only attempts (1-3); continuations forbid new MinerU submissions.")
    parser.add_argument("--pending-task-retry-delay", type=int, default=60)
    parser.add_argument("--extraction-timeout", type=int, default=0,
                        help="Shared wall-clock seconds for all batches and continuations (0 = existing unbounded wrapper behavior).")
    parser.add_argument("--institution-ocr-fallback", action="store_true",
                        help="Continue eligible institution or consulting sources with original PDF OCR.")
    parser.add_argument("--exact-institution-inputs", action="store_true",
                        help="Process an already restored Institution intake without adding other held originals.")
    parser.add_argument("--watermark", default="KC桌面")
    args = parser.parse_args()
    if args.institution_ocr_fallback:
        institution = os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1'
        consulting = (os.environ.get('MINERU_CHECKPOINT_SCOPE') == 'consulting'
                      and os.environ.get('MINERU_LEDGER_BACKEND') == 'r2')
        if (not args.chart_source_only or not (institution or consulting)
                or os.environ.get('MINERU_FORBID_NEW_SUBMISSIONS') == '1'):
            parser.error('--institution-ocr-fallback requires normal institution or consulting source-only extraction')
    if not 0 <= args.extraction_timeout <= 7200:
        parser.error('--extraction-timeout must be between zero and 7200 seconds')
    args._extraction_deadline = time.monotonic() + args.extraction_timeout if args.extraction_timeout else None

    input_dir = Path(args.input_dir).resolve()
    output_dir = Path(args.output_dir).resolve()
    output_dir.mkdir(parents=True, exist_ok=True)
    backlog_deferred = 0
    dependencies_enabled = os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1'
    if args.exact_institution_inputs and not dependencies_enabled:
        parser.error('--exact-institution-inputs requires the Institution dependency backlog')
    if dependencies_enabled:
        if (args.shard_index != 0 or args.shard_count != 1 or args.max_reports_per_shard != 0
                or args.max_total_reports != 0 or as_bool(args.skip_existing)):
            raise ValueError('Institution backlog requires complete unsharded selection and skip-existing=false')
        from institution_dependency_backlog import cli_ledger, resume
        ledger = cli_ledger(output_dir)
        args._institution_source_names, acknowledgements = {}, {}
        if not args.exact_institution_inputs:
            args._institution_source_names, acknowledgements, backlog_deferred = resume(
                ledger, input_dir, allow_ocr=args.institution_ocr_fallback)
        (output_dir/'institution-resume-context.json').write_text(json.dumps(acknowledgements))
    all_pdfs = find_pdfs(input_dir, output_dir)
    if not all_pdfs:
        if os.environ.get('INSTITUTION_DEPENDENCY_BACKLOG') == '1':
            write_summary(output_dir, {'status': 'dependencies_deferred' if backlog_deferred else 'no_new_sources',
                'generated_report_count': 0, 'deferred_sources': backlog_deferred, 'failures': 0, 'batches': []})
            return 0
        print(f"ERROR: No PDFs found under {input_dir}", file=sys.stderr)
        return 2

    sharded_pdfs = apply_shard_filter(all_pdfs, args)
    if not sharded_pdfs:
        log(f"Shard {args.shard_index}/{args.shard_count} has no PDFs. Nothing to do.")
        write_empty_summary(output_dir, input_dir, args, total_pdf_count=len(all_pdfs))
        return 0

    records: list[PDFRecord] = [(idx + 1, pdf) for idx, pdf in enumerate(sharded_pdfs)]
    records, skipped_existing = split_existing(
        records,
        output_dir,
        skip_existing=as_bool(args.skip_existing),
        chart_source_only=args.chart_source_only,
        generate_xhs=args.generate_xhs,
    )
    if not records:
        log(f"Shard {args.shard_index}/{args.shard_count}: all {len(sharded_pdfs)} PDFs are already converted. Skipping MinerU.")
        write_empty_summary(output_dir, input_dir, args, total_pdf_count=len(all_pdfs), skipped=skipped_existing)
        return 0

    batch_size = int(args.batch_size)
    if not 1 <= batch_size <= 5:
        raise ValueError("MinerU batch_size must remain between one and five")
    continue_on_error = str(args.continue_on_batch_error).lower() in {"1", "true", "yes", "y", "on"}
    log(
        f"Found {len(all_pdfs)} total PDFs; shard {args.shard_index}/{args.shard_count} "
        f"has {len(sharded_pdfs)} PDFs, skips {len(skipped_existing)} already converted, "
        f"will process {len(records)} PDFs with batch_size={batch_size}."
    )

    summary: list[dict[str, Any]] = []
    failures = 0
    if dependencies_enabled:
        from institution_dependency_backlog import group_unsubmitted_sources
        batches = group_unsubmitted_sources(ledger, records, input_dir, args._institution_source_names, batch_size,
                                            allow_ocr=args.institution_ocr_fallback)
    else:
        batches = [records[start:start+batch_size] for start in range(0, len(records), batch_size)]
    for batch_index, batch in enumerate(batches, 1):
        try:
            result = run_batch(batch_index, batch, args)
        except Exception as exc:
            result = {
                "batch_index": batch_index,
                "pdf_count": len(batch),
                "files": [str(p) for _idx, p in batch],
                "returncode": 99,
                "status": "failed",
                "error": str(exc),
            }
        summary.append(result)
        if result.get("returncode") != 0:
            failures += 1
            log(f"Batch {batch_index} failed: {result}")
            if not continue_on_error:
                break

    generated_report_count = count_generated_report_dirs(
        output_dir,
        chart_source_only=args.chart_source_only,
        generate_xhs=args.generate_xhs,
    )

    if dependencies_enabled:
        from institution_dependency_backlog import deferred_count
        backlog_deferred = deferred_count(ledger, acknowledgements)
    total_deferred = backlog_deferred if dependencies_enabled else sum(item.get('deferred_sources', 0) for item in summary)
    write_summary(output_dir, {
        "input_dir": str(input_dir),
        "total_pdf_count_before_shard": len(all_pdfs),
        "pdf_count_before_skip": len(sharded_pdfs),
        "pdf_count": len(records),
        "generated_report_count": generated_report_count,
        "batch_size": batch_size,
        "shard_index": int(args.shard_index),
        "shard_count": int(args.shard_count),
        "max_reports_per_shard": int(args.max_reports_per_shard),
        "max_total_reports": int(args.max_total_reports),
        "skip_existing": as_bool(args.skip_existing),
        "chart_source_only": bool(args.chart_source_only),
        "skipped_existing_count": len(skipped_existing),
        "skipped_existing": skipped_existing,
        "failures": failures,
        "status": "failed" if failures else (("generated_with_dependencies_deferred" if generated_report_count else "dependencies_deferred") if total_deferred else "completed"),
        "deferred_sources": total_deferred,
        "batches": summary,
    })
    if failures:
        log(f"Completed with {failures} failed batch(es). See {output_dir / 'batch_run_summary.json'}")
        # Continuing independent batches never converts incomplete extraction to green.
        return 75 if all(item.get("returncode") in (0, 75) for item in summary) else 2
    log(f"Generated {generated_report_count} report directories; dependency-held sources={total_deferred}.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
