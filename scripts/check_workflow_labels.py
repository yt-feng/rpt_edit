"""Check public workflow labels and references without printing rejected content."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
import re
import sys

import yaml


# Use concise functional names. Extend this general vocabulary during review
# when a new kind of component needs a precise description.
WORDS = frozenset("""
access accessibility account activity and archive artifact assembly assets attribution audio
audit automated automation backfill backup batch benchmarks boundary branch build bundle cache
candidate caption catalog check checkpoint checks claim cleanup client collection comparison
components compute configuration connection connectivity consistency content continuation
control cost credential daily data delivery dependency deployment diagnostics digest directory
discovery discussion document domain download draft environment export extraction failed feed
field figure format formatting generation guide handoff health identity image import
incremental index ingestion inspection installation intake integration integrity interface
language library linkage lint list maintenance manifest manual media metadata migration mirror
model network notice notification notifications numeric operations output package packaging
page parser performance permissions plan policy prefill preflight preparation preview
processing public quality queue readiness receipt reconciliation reconstruction recovery
redirect refresh regression release rendering repair replay repository request resource
restore result retention retrieval review routing run runner runtime scan schedule scheduling
security serialization service shard smoke snapshot source stability status storage summary
synchronization task test testing tests text title transfer translation transport unit update
usage validation validity variant verification version video weekly worker workspace
""".split())
TEMPLATE_WORDS = WORDS | set("""
automatic chart edge for from latest manual neutral partial recovered repository_dispatch
workflow_dispatch
""".split())
FIELDS = set("""
false true format github.event_name github.event.client_payload.source_generation
inputs.allow_source_fallback inputs.continuation_evidence inputs.date_folder inputs.diagnose_runtime
inputs.dispatch_request_id inputs.drafts_only inputs.dropbox_date_folder inputs.failed_shards inputs.locale_followup_source
inputs.locales inputs.operation inputs.ordinary_request_sha256 inputs.publication_mode inputs.seconds
inputs.source_generation inputs.source_handoff_run_id inputs.source_mode inputs.source_run_id
inputs.translation_scope
""".split())
EXPRESSION = re.compile(r"\$\{\{(.*?)\}\}", re.S)
LITERAL = re.compile(r"'([^']*)'")


def valid_title(name):
    return (isinstance(name, str) and len(name) <= 58
            and re.fullmatch(r"[A-Z][a-z]+(?: [a-z]+){1,5}", name) is not None
            and set(name.lower().split()) <= WORDS)


def valid_template(title):
    if not isinstance(title, str) or not EXPRESSION.search(title):
        return False
    # Keep only the reviewed routing fields and batch identifiers needed to
    # match historical runs. Raw event text must never become a default title.
    text = EXPRESSION.sub(" ", title)
    for expr in EXPRESSION.findall(title):
        text += " " + " ".join(LITERAL.findall(expr))
        code = LITERAL.sub(" ", expr)
        fields = re.findall(r"[A-Za-z][A-Za-z0-9_.]*", code)
        if not fields or not set(fields) <= FIELDS:
            return False
        if re.sub(r"[A-Za-z][A-Za-z0-9_.]*|[!=&|(),\s]", "", code):
            return False
    text = re.sub(r"\{[012]\}|\b14400\b", " ", text)
    if re.search(r"[^a-zA-Z_\s();\[\]]", text):
        return False
    words = re.findall(r"[a-z_]+", text.lower())
    return bool(words) and set(words) <= TEMPLATE_WORDS


def problems(files):
    names = Counter()
    producers = []
    for path, spec in files.items():
        name, title = spec.get("name"), spec.get("run-name")
        if not valid_title(name):
            yield path, "use a short, functional workflow name"
        elif names[name]:
            yield path, "duplicate workflow name"
        if isinstance(name, str):
            names[name] += 1
        if not title or (title != name and not valid_template(title)):
            yield path, "set an explicit run-name matching the name or a reviewed batch template"
        events = spec.get("on", spec.get(True))
        if isinstance(events, dict) and "workflow_run" in events:
            trigger = events["workflow_run"] or {}
            values = trigger.get("workflows", [])
            for producer in [values] if isinstance(values, str) else values:
                producers.append((path, producer))
    for path, producer in producers:
        if names[producer] != 1:
            yield path, "workflow_run must reference one existing producer"


def main():
    folder = Path(__file__).resolve().parents[1] / ".github" / "workflows"
    files = {}
    for path in sorted(folder.iterdir()):
        if path.suffix not in {".yaml", ".yml"}:
            continue
        try:
            spec = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (UnicodeError, yaml.YAMLError):
            spec = None
        if not isinstance(spec, dict):
            print(f"::error file={path.name}::Invalid workflow definition")
            return 1
        files[path.name] = spec
    errors = list(problems(files))
    for path, reason in errors:
        print(f"::error file=.github/workflows/{path}::{reason}")
    print(f"Checked {len(files)} workflow definitions, {len(errors)} label errors")
    return int(bool(errors) or not files)


if __name__ == "__main__":
    sys.exit(main())
