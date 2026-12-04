"""Connect long-report Actions jobs to the standard renderer's private memo."""
import argparse
import json
import os
from pathlib import Path
import subprocess
import sys

import portal_translation_shards as shards

HERE = Path(__file__).resolve().parent


def merge(plan_path, directory, counts, shard, report=None):
    plan = shards.load_plan(plan_path)
    for record in shards.shard_records(plan, shard):
        number = record['global_index']
        if report is not None and number != report:
            continue
        parts = counts.get(str(number))
        if parts is not None:
            subprocess.run([sys.executable, str(HERE / 'pdf_part_cache.py'), 'merge',
                            '--plan', str(plan_path), '--directory', str(directory),
                            '--report', str(number), '--parts', str(parts)], check=True)


def translate(command, checkpoint):
    with subprocess.Popen(command) as worker:
        try:
            while True:
                try:
                    status = worker.wait(timeout=900)
                    break
                except subprocess.TimeoutExpired:
                    try:
                        checkpoint('save')
                    except Exception as exc:
                        print(f'::warning::Periodic PDF part save failed ({type(exc).__name__})', flush=True)
        except BaseException:
            worker.kill()
            raise
    if status:
        checkpoint('save')
        raise RuntimeError(f'PDF part translation failed ({status})')
    checkpoint('finish')


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=['restore', 'translate', 'merge'])
    args = parser.parse_args()
    temp = Path(os.environ['RUNNER_TEMP'])
    cache = Path(os.environ['REPORT_TRANSLATION_CACHE_DIR'])
    if args.action == 'merge':
        report = os.environ.get('REPORT_GLOBAL_INDEX')
        merge(temp / 'translation-plan/plan.json', cache, json.loads(os.environ['PDF_COUNTS']),
              int(os.environ['RENDER_SHARD_INDEX']), int(report) if report else None)
        return
    plan = temp / 'plan.json'
    report = os.environ['PDF_REPORT']
    shared = ['--plan', str(plan), '--report', report, '--part', os.environ['PDF_PART'],
              '--parts', os.environ['PDF_PARTS']]

    def checkpoint(action, *extra):
        subprocess.run([sys.executable, str(HERE / 'pdf_part_cache.py'), action,
                        '--directory', str(cache), *shared, *extra], check=True)

    if args.action == 'restore':
        frozen = shards.load_plan(plan)
        scope = (f"pdf-{frozen['plan_sha256'][:32]}-report-{report}" if os.environ.get('PDF_BY_REPORT')
                 else shards.checkpoint_scope(frozen, (int(report) - 1) // frozen['reports_per_shard']))
        checkpoint('restore', '--seed-scope', scope)
    else:
        os.environ['REPORT_REUSE_RETAINED_LINES'] = '1'
        translate([sys.executable, str(HERE / 'pdf_line_prefill.py'), *shared,
                   '--date-dir', str(temp / os.environ['PDF_DATE'])], checkpoint)


if __name__ == '__main__':
    main()
