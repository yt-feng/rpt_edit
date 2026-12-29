"""Check public workflow labels and references without printing rejected content."""
from __future__ import annotations

import argparse
from collections import Counter
from pathlib import Path
import re
import subprocess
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


# Only proper nouns, acronyms and capitalized sentence starters need review.
# Routine prose stays free-form. Do not keep a list of private names here.
DISPLAY_TERMS = set("""
A AES AI API APIs Accept Acceptance Acknowledge Actions Active Add Admit All Also Analyze
Append Apply Approval Approve Approximate Arabic Archive Article Artifact Asia Assemble Assert
Attach Audit Authenticate Authenticated Automatic B Backfill Base Baseline Batch Behavior Beijing Bind Block
Blocked Build CDN CI CLI CPU Cache Call Cancel Canonical Cap Capture Catalog Check Checkout
Checkpoint Chinese Choose Clean Clear Cloud Collect Comma Commit Committed Compare Complete
Completed Compute Configure Confirm Connect Continue Count DATE DD Daily Date Days Debug
December Decrypt Default Defaults Delete Deploy Describe Detect Diagnose Directory Disable Dispatch
Document Download Draft Durable Empty Enable Encrypt Enforce English Evaluate Exact Exercise
Existing Expand Expected Explicit Explicitly Export Extended Extract FTP Fail Failed Fetch Files Finalize
Find Format Freeze French GCM GET GPU Gate Generate Generated Generation Git GitHub Go HEAD
HTML HTTP HTTPS Hand Handoff Historical Hot ID IDs Ignore Immediate Immutable Import Include
Inclusive Incremental Initialize Inject Inspect Install Internal JPEG JSON Japanese JavaScript
Keep Korean LaTeX Last Latest Leave Legacy Link Lint Linux List Load Locate Lookback MM MP4
Manage Mandarin Manual Mark Mask Match Material Materialize Max Maximum Merge Minimum Model
Monitor Mutually Neutral No Node Notify Number Numeric OCR OK ORM OS Object October One Only
Operate Optional Optionally Original Other Output Overwrite PDF PDFs PEM PNG PR Package
Parallel Per Persist Plan Populate Prepare Preserve Preview Previews Previously Print Private
Probe Process Produce Producer Project Prove Prune Public Publication Publish Published Pull
Python Q8 Queue RSA RSA3072 Re Read Rebuild Recent Recheck Reconcile Record Recover Recovery
Recursively Refresh Regroup Rehearse Reject Remove Render Rendered Repair Replay Report
ReportLab Reports Repository Reprocess Reproduce Request Require Required Requires Research
Reserve Resilient Resolve Restart Restore Restored Resume Retain Retrieve Retry Reuse Revalidate Revert Review
Roll Root Run Rust SDK SFTP SHA SHA1 SHA256 SQL SSH SVG Sanitize Save Schema Select Selection
Send Set Shanghai Show Simulate Skip Smoke Snapshot Source Sources Split Stage Start Stop Storage
Store Submit Successful Summarize Summary Synchronize Synthesize TLS Target Terms Test
Transfer Translate Translated Translation Trigger TypeScript Typeset UI URL URLs UTC UTF Undo Unique
Up Update Upload Uploaded Use Validate Verified Verify Video View Wait Wake Warm Whether Windows
Wording Worker Write X X509 XML XeLaTeX YAML YYMMDD YYYY YYYYMMDD ZIP ZIPs Zero macOS
""".split())
MATRIX_FIELD = re.compile(r"\$\{\{\s*matrix\.(?:locale|part|parts|profile|report)\s*\}\}")
CONTACT = re.compile(r"@|://|\b[a-z0-9.-]+\.(?:com|net|org|io|dev|app)\b|\b\d{10,}\b", re.I)


def valid_detail(value):
    if not isinstance(value, str) or not value.strip():
        return False
    text = MATRIX_FIELD.sub("", value)
    # Unreviewed script names and free-form routing phrases must not bypass the
    # vocabulary check by producing no tokens or using only lowercase words.
    if (not text.isascii() or "${{" in text or CONTACT.search(text)
            or re.search(r"\bvia\b", text, re.I)):
        return False
    words = re.findall(r"[A-Za-z]+[A-Za-z0-9]*", text)
    return bool(words) and all(w in DISPLAY_TERMS or w.islower() for w in words)


def step_labels(steps):
    for step in steps:
        if "name" in step:
            yield step["name"]
            continue
        if "run" in step:
            # Only standard setup commands may become implicit step labels.
            command = str(step["run"]).strip()
            if command == "git --version" or re.fullmatch(
                r"python3? -m pip install [a-zA-Z0-9_ .,'\"=<>!~+-]+", command
            ):
                continue
            yield None
        elif step.get("uses", "").startswith("./"):
            yield None


def action_labels(action):
    yield action.get("name")
    yield action.get("description")
    for group in ("inputs", "outputs"):
        for field in (action.get(group) or {}).values():
            if "description" in field:
                yield field["description"]
    yield from step_labels((action.get("runs") or {}).get("steps", []))


def details(spec, events):
    if isinstance(events, dict):
        dispatch = events.get("workflow_dispatch") or {}
        for field in (dispatch.get("inputs") or {}).values():
            if "description" in field:
                yield field["description"]
    for key, job in spec.get("jobs", {}).items():
        yield job.get("name", key)
        yield from step_labels(job.get("steps", []))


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
        for description in details(spec, events):
            if not valid_detail(description):
                yield path, "use generic labels for jobs, commands and manual inputs"
                break
        if isinstance(events, dict) and "workflow_run" in events:
            trigger = events["workflow_run"] or {}
            values = trigger.get("workflows", [])
            for producer in [values] if isinstance(values, str) else values:
                producers.append((path, producer))
    for path, producer in producers:
        if names[producer] != 1:
            yield path, "workflow_run must reference one existing producer"


def new_entry_errors(files, existing):
    # Keep established paths usable by callers. For new files, use the same
    # component vocabulary as the public run list, including renamed files.
    for filename in files.keys() - existing:
        stem = Path(filename).stem
        if not re.fullmatch(r"[a-z]+(?:-[a-z]+){1,5}", stem) or not valid_title(
            stem.replace("-", " ").capitalize()
        ):
            yield "Use short functional names with hyphens for new workflow files"


def parent_entries(folder):
    raw = subprocess.check_output(
        ["git", "ls-tree", "--name-only", "-z", "HEAD^1:.github/workflows"],
        cwd=folder.parent.parent,
    )
    return {item.decode("utf-8", errors="replace") for item in raw.split(b"\0") if item}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--compare-parent", action="store_true",
                        help="Check new workflow paths against the first parent of HEAD")
    args = parser.parse_args()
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
    action_errors = []
    actions = folder.parent / "actions"
    paths = sorted(p for p in actions.rglob("*") if p.name in {"action.yml", "action.yaml"})
    for path in paths:
        try:
            definition = yaml.safe_load(path.read_text(encoding="utf-8"))
            if not isinstance(definition, dict) or not all(map(valid_detail, action_labels(definition))):
                action_errors.append(path)
        except (UnicodeError, yaml.YAMLError):
            action_errors.append(path)
    for path in action_errors:
        rel = path.relative_to(folder.parent.parent)
        print(f"::error file={rel}::Check shared component labels and descriptions")
    for path, reason in errors:
        print(f"::error file=.github/workflows/{path}::{reason}")
    path_errors = []
    if args.compare_parent:
        try:
            path_errors = list(new_entry_errors(files, parent_entries(folder)))
        except (OSError, subprocess.CalledProcessError):
            print("::error::Cannot verify new entry points. Check out the first parent.")
            return 1
        for reason in path_errors:
            print(f"::error::{reason}")
    total = len(errors) + len(action_errors) + len(path_errors)
    print(f"Checked {len(files)} workflow definitions and {len(paths)} shared components, {total} label errors")
    return int(bool(total) or not files)


if __name__ == "__main__":
    sys.exit(main())
