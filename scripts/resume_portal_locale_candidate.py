#!/usr/bin/env python3
"""Restore an already uploaded inactive locale candidate without remote writes."""
from __future__ import annotations

from github_latest_jobs import named_steps
import argparse
import base64
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
import hashlib
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
from typing import Any, Callable, Iterable, Iterator
from urllib.error import HTTPError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener
import zipfile

import publish_static_slot as publisher
import check_portal_app_budget as app_budget
from edge_route_cutover import request_status
import verify_portal_chinese_parity as parity
from verify_prepared_static_slot import (
    read_json_object as read_bounded_json_object, read_verified_candidate_body, static_tree_sha256,
)
from portal_locale_manifest import (
    LocaleManifestError, MAX_LOCALE_MANIFEST_BYTES, parse_locale_manifest, validate_translation_resolution,
)
from verify_portal_locale_routes import RouteVerificationError, declared_checks
import r2_transport
from r2_transport import read_r2_bytes


LOCALES = ("ko", "ja", "ar")
WORKFLOW_PATH = ".github/workflows/neutral-edge-cutover.yml"
AUDIT_STEP = "Verify isolated multilingual shadow worker"
REQUIRED_STEPS = (
    "Validate complete static release",
    "Verify protected Chinese release after locale build",
    "Upload inactive static slot and immutable runtime",
)
LIVE_ACCEPTANCE_STEP = "Accept prepared release through the live edge"
ROLLBACK_STEP = "Roll back failed release or completed rehearsal"
ROLLBACK_VERIFY_STEP = "Verify exact previous release after rollback"
OUTCOME_STEP = "Enforce transactional outcome"
ENGLISH_BIND_STEP = "Bind the exact prepared English version after protected approval"
ENGLISH_AUDIT_STEP = "Audit live English previews, private access boundary and version binding"
ENGLISH_ROLLBACK_STEP = "Verify English returned to the exact previous site version after rollback"
PREPARED_ARTIFACT_STEPS = (
    "Publish multilingual review identity",
    "Build public validation artifact",
    "Upload release validation artifact",
)
CUTOVER_PREREQUISITES = (
    "Download release validation artifact",
    "Prove live release is unchanged before cutover",
    "Capture exact edge rollback target",
    "Verify committed candidate immediately before cutover",
    "Deploy prepared neutral edge release",
)
DIAGNOSTICS = (
    "locale-preflight-diagnostics.json", "locale-full-diagnostics.json",
    "chinese-parity.json", "chinese-performance.json",
)
RETENTION_DIAGNOSTICS = (
    "locale-retention.json", "locale-retention-active-manifest.json",
    "chinese-parity.json", "chinese-performance.json",
)
SOURCE_PROOF = "chinese-locale-source.json"
# Real per-locale diagnostics include detailed accounting for the complete
# existing catalog (about 215 MiB each in run 43807184739). They are not small
# approval receipts. Keep the complete JSON and all semantic checks, while
# bounding both each expanded member and total expanded diagnostic bytes.
DIAGNOSTIC_MAX_BYTES = {
    'locale-preflight-diagnostics.json': 256 * 1024 * 1024,
    'locale-full-diagnostics.json': 256 * 1024 * 1024,
    'chinese-parity.json': 16 * 1024 * 1024,
    'chinese-performance.json': 16 * 1024 * 1024,
    'locale-retention.json': 64 * 1024 * 1024,
    'locale-retention-active-manifest.json': 64 * 1024 * 1024,
    SOURCE_PROOF: 64 * 1024 * 1024,
}
MAX_DIAGNOSTICS_EXPANDED_BYTES = 512 * 1024 * 1024
PUBLIC_PATHS = frozenset((
    "index.html", "feed.xml", "assets/app.js", "assets/styles.css", "assets/locale.css",
    "assets/locale-runtime.js", "data/catalog.json", "data/catalog_preview.json",
    "data/release-semantics.json", "data/chart_search_index.json", "data/i18n/manifest.json", "sitemap-baidu.xml",
    *(f"sitemap-{locale}.xml" for locale in LOCALES),
))
SHA40 = re.compile(r"[0-9a-f]{40}\Z")
MAX_API_BYTES = 64 * 1024 * 1024
# Artifact ZIPs contain the full diagnostics, rather than a small API response.
# The per-download limit remains the validated GitHub artifact size below.
MAX_ARTIFACT_DOWNLOAD_BYTES = 512 * 1024 * 1024
MAX_APP_BUNDLE_BYTES = 16 * 1024 * 1024
DOWNLOAD_WORKERS = 16


class ResumeError(RuntimeError):
    pass


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ResumeError(message)


def decode_json(data: bytes, label: str) -> dict[str, Any]:
    try:
        payload = json.loads(data)
    except (UnicodeDecodeError, ValueError) as error:
        raise ResumeError(f"{label} is invalid JSON") from error
    require(isinstance(payload, dict), f"{label} must be an object")
    return payload


class GitHubRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        require(urlsplit(newurl).scheme == "https", "GitHub download redirected outside HTTPS")
        redirected = super().redirect_request(request, fp, code, msg, headers, newurl)
        if redirected and urlsplit(request.full_url).netloc != urlsplit(newurl).netloc:
            redirected.remove_header("Authorization")
        return redirected


def phase(name: str) -> None:
    print(f"Locale resume phase={name}", flush=True)


class GitHubClient:
    def __init__(self, token: str):
        require(bool(token), "GH_TOKEN is required")
        self.token = token
        self.opener = build_opener(GitHubRedirect())

    def _read(self, path: str, *, maximum: int) -> bytes:
        require(path.startswith("/repos/"), "Unexpected GitHub API route")
        request = Request("https://api.github.com" + path, headers={
            "Authorization": "Bearer " + self.token,
            "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28",
            "User-Agent": "Portal-Locale-Resume/1.0",
        })
        try:
            with self.opener.open(request, timeout=60) as response:
                body = response.read(maximum + 1)
        except HTTPError as error:
            # Report the requested API route, never a redirected signed URL or
            # response headers. GitHub's bounded JSON message explains token
            # permission failures that would otherwise appear as bare HTTP 403.
            message = ""
            try:
                payload = json.loads(error.read(8192))
                value = payload.get("message") if isinstance(payload, dict) else None
                if isinstance(value, str):
                    value = value.replace(self.token, "[redacted]")
                    value = re.sub(r"https?://[^\s<>\"']+", "[URL omitted]", value)
                    value = re.sub(r"\b(?:gh[pousr]_[A-Za-z0-9_]+|github_pat_[A-Za-z0-9_]+)", "[redacted]", value)
                    message = " message=" + " ".join(value.split())[:500]
            except (OSError, UnicodeDecodeError, ValueError):
                pass
            finally:
                error.close()
            raise ResumeError(f"GitHub API request failed: route={urlsplit(path).path} status={error.code}{message}") from None
        require(len(body) <= maximum, "GitHub response is oversized")
        return body

    def bytes(self, path: str) -> bytes:
        return self._read(path, maximum=MAX_API_BYTES)

    def artifact_bytes(self, path: str, *, size_in_bytes: int) -> bytes:
        require(re.fullmatch(r"/repos/[^/?#]+/[^/?#]+/actions/artifacts/[1-9][0-9]*/zip", path) is not None,
                "Unexpected GitHub artifact route")
        require(type(size_in_bytes) is int and 0 < size_in_bytes <= MAX_ARTIFACT_DOWNLOAD_BYTES,
                "Diagnostics artifact download size is invalid or exceeds its byte bound")
        return self._read(path, maximum=size_in_bytes)

    def json(self, path: str) -> dict[str, Any]:
        return decode_json(self.bytes(path), "GitHub response")


def live_state(origin: str) -> dict[str, Any]:
    parsed = urlsplit(origin)
    require(parsed.scheme == "https" and bool(parsed.netloc) and not parsed.username
            and not parsed.password and parsed.path in {"", "/"} and not parsed.query
            and not parsed.fragment, "LIVE_ORIGIN must be a bare HTTPS origin")
    status, headers, body = request_status(
        origin.rstrip("/") + "/.well-known/edge-state", method="GET", headers={"Cache-Control": "no-cache"},
    )
    require(status == 200, f"Live identity request failed: route=/.well-known/edge-state status={status}")
    # request_status reads at most 64 KiB. Reject a full buffer because it may
    # have been truncated; the Edge identity document is only a few hundred bytes.
    require(len(body) < 65536, "Live identity response is oversized or truncated")
    content_length = headers.get("content-length")
    require(content_length is None or (content_length.isdigit() and int(content_length) <= 65536),
            "Live identity response content length is invalid or oversized")
    return decode_json(body, "Live identity")


def paged_rows(github: Any, path: str, field: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for page in range(1, 101):
        payload = github.json(f"{path}?per_page=100&page={page}")
        batch = payload.get(field)
        require(isinstance(batch, list) and all(isinstance(row, dict) for row in batch), f"GitHub {field} list is invalid")
        rows.extend(batch)
        if len(batch) < 100:
            return rows
    raise ResumeError(f"GitHub {field} pagination exceeded its bound")


def source_steps(job: dict[str, Any]) -> dict[str, dict[str, Any]]:
    steps = named_steps(job.get("steps"), {
        'Verify the protected source after building variants': 'Verify protected Chinese release after locale build',
    })
    require(isinstance(steps, list) and bool(steps), "Source job has no step evidence")
    require(all(isinstance(step, dict) and isinstance(step.get("name"), str) and step["name"]
                and type(step.get("number")) is int and step["number"] > 0 for step in steps),
            "Source step identity is invalid")
    require(len({step["name"] for step in steps}) == len(steps)
            and len({step["number"] for step in steps}) == len(steps),
            "Source step identity is ambiguous")
    return {step["name"]: step for step in steps}


def verify_failed_cutover(jobs: list[dict[str, Any]], prepare: dict[str, Any],
                          prepared_steps: dict[str, dict[str, Any]]) -> dict[str, Any]:
    require(all(step.get("status") == "completed" and step.get("conclusion") in {"success", "skipped"}
                for step in prepared_steps.values()), "Successful preparation contains incomplete or failed steps")
    for name in (*REQUIRED_STEPS, *PREPARED_ARTIFACT_STEPS):
        require(prepared_steps.get(name, {}).get("conclusion") == "success",
                f"Source prerequisite did not succeed: {name}")
    upload_number = prepared_steps[REQUIRED_STEPS[2]]["number"]
    require(all(prepared_steps[name]["number"] < upload_number for name in REQUIRED_STEPS[:2]),
            "Source validation did not precede candidate upload")
    artifact_numbers = [prepared_steps[name]["number"] for name in PREPARED_ARTIFACT_STEPS]
    require(upload_number < artifact_numbers[0] < artifact_numbers[1] < artifact_numbers[2],
            "Source validation artifact was not published after candidate upload")
    selected = [job for job in jobs if job.get("name") == "cutover"]
    require(len(selected) == 1, "Source must have one failed cutover job")
    cutover = selected[0]
    require(cutover.get("status") == "completed" and cutover.get("conclusion") == "failure",
            "Source cutover must have completed with a recoverable failure")
    require(type(cutover.get("id")) is int and cutover["id"] > 0, "Source cutover job identity is invalid")
    require(all(other is prepare or other is cutover or
                (other.get("status") == "completed" and other.get("conclusion") in {"skipped", "success"})
                for other in jobs), "Another source job failed or is incomplete")
    require(not any(other is not cutover and other.get("conclusion") == "success"
                    and "cutover" in str(other.get("name", "")) for other in jobs),
            "Source run already completed another cutover")
    steps = source_steps(cutover)
    require(all(step.get("status") == "completed" and step.get("conclusion") in {"success", "skipped", "failure"}
                for step in steps.values()), "Source cutover has incomplete or cancelled steps")
    failures = {name for name, step in steps.items() if step.get("conclusion") == "failure"}
    guard = "Verify committed candidate immediately before cutover"
    if failures == {ENGLISH_BIND_STEP, OUTCOME_STEP}:
        guard = ENGLISH_BIND_STEP
    if failures == {guard, OUTCOME_STEP}:
        # A runner/import failure here has not deployed anything. Reuse only the
        # immutable prepared bytes, after proving every deployment/rollback step
        # was skipped. Recovery still verifies every object and the live baseline
        # and requires fresh exact-version approval; the failed guard is rerun.
        for name in CUTOVER_PREREQUISITES[:3]:
            require(steps.get(name, {}).get('conclusion') == 'success',
                    f'Source pre-deployment prerequisite did not succeed: {name}')
        skipped = ('Deploy prepared neutral edge release', LIVE_ACCEPTANCE_STEP,
                   'Audit extended locale pages after live cutover', ROLLBACK_STEP, ROLLBACK_VERIFY_STEP)
        if ENGLISH_BIND_STEP in steps and guard != ENGLISH_BIND_STEP: skipped = (ENGLISH_BIND_STEP, *skipped)
        if ENGLISH_AUDIT_STEP in steps:
            position = skipped.index(ROLLBACK_STEP)
            skipped = (*skipped[:position], ENGLISH_AUDIT_STEP, *skipped[position:])
        if ENGLISH_ROLLBACK_STEP in steps: skipped = (*skipped, ENGLISH_ROLLBACK_STEP)
        for name in skipped:
            require(steps.get(name, {}).get('conclusion') == 'skipped',
                    f'Pre-deployment recovery requires a skipped step: {name}')
        ordered = (*CUTOVER_PREREQUISITES[:3], guard, *skipped, OUTCOME_STEP)
        numbers = [steps[name]['number'] for name in ordered]
        require(numbers == sorted(numbers), 'Source pre-deployment evidence is out of order')
        require(all(step.get('conclusion') == 'success' for step in steps.values()
                    if step['number'] < steps[guard]['number']),
                'Source skipped a pre-deployment prerequisite')
        return {'source_failure_phase': 'pre_deployment_guard', 'source_cutover_job_id': cutover['id'],
                'source_rollback_verified': False, 'source_deployment_performed': False}
    # The final guard deliberately fails after a failed acceptance, even when
    # rollback succeeds. No independent failure is permitted alongside it.
    acceptance = ENGLISH_AUDIT_STEP if failures == {ENGLISH_AUDIT_STEP, OUTCOME_STEP} else LIVE_ACCEPTANCE_STEP
    require(failures == {acceptance, OUTCOME_STEP},
            "Source cutover did not fail only at live acceptance and its outcome guard")
    if acceptance == ENGLISH_AUDIT_STEP:
        for name in (ENGLISH_BIND_STEP, LIVE_ACCEPTANCE_STEP, ENGLISH_ROLLBACK_STEP):
            require(steps.get(name, {}).get('conclusion') == 'success', 'English recovery lacks exact bind/live/rollback evidence')
        require(steps.get('Audit extended locale pages after live cutover', {}).get('conclusion') in {'success', 'skipped'},
                'English failure also has incomplete extended acceptance')
    elif ENGLISH_BIND_STEP in steps:
        enabled = steps[ENGLISH_BIND_STEP]['conclusion'] == 'success'
        require(steps[ENGLISH_BIND_STEP]['conclusion'] in {'success', 'skipped'} and
                steps.get(ENGLISH_AUDIT_STEP, {}).get('conclusion') == 'skipped' and
                steps.get(ENGLISH_ROLLBACK_STEP, {}).get('conclusion') == ('success' if enabled else 'skipped'),
                'English recovery lacks exact previous-version rollback evidence')
    for name in (*CUTOVER_PREREQUISITES, ROLLBACK_STEP, ROLLBACK_VERIFY_STEP):
        require(steps.get(name, {}).get("conclusion") == "success",
                f"Source cutover prerequisite did not succeed: {name}")
    ordered_names = (*CUTOVER_PREREQUISITES, LIVE_ACCEPTANCE_STEP, ROLLBACK_STEP, ROLLBACK_VERIFY_STEP, OUTCOME_STEP)
    if ENGLISH_BIND_STEP in steps:
        ordered_names = (*CUTOVER_PREREQUISITES[:4], ENGLISH_BIND_STEP, CUTOVER_PREREQUISITES[4],
                         LIVE_ACCEPTANCE_STEP, ENGLISH_AUDIT_STEP, ROLLBACK_STEP, ROLLBACK_VERIFY_STEP,
                         ENGLISH_ROLLBACK_STEP, OUTCOME_STEP)
        if acceptance == ENGLISH_AUDIT_STEP:
            require(steps[LIVE_ACCEPTANCE_STEP]['number'] < steps['Audit extended locale pages after live cutover']['number']
                    < steps[ENGLISH_AUDIT_STEP]['number'], 'Source English/extended acceptance evidence is out of order')
    numbers = [steps[name]["number"] for name in ordered_names]
    require(numbers == sorted(numbers), "Source cutover rollback evidence is out of order")
    require(all(step.get("conclusion") == "success" for step in steps.values()
                if step["number"] < steps[LIVE_ACCEPTANCE_STEP]["number"]),
            "Source cutover skipped a pre-deployment prerequisite")
    return {"source_failure_phase": "english_acceptance_rolled_back" if acceptance == ENGLISH_AUDIT_STEP else "live_acceptance_rolled_back", "source_cutover_job_id": cutover["id"],
            "source_rollback_verified": True}


def verify_source_run(github: Any, repository: str, run_id: int, attempt: int, commit: str) -> tuple[dict[str, Any], str, str, dict[str, Any]]:
    require(bool(re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository)), "GITHUB_REPOSITORY is invalid")
    require(run_id > 0 and attempt > 0, "Source run and attempt must be positive")
    require(bool(SHA40.fullmatch(commit)), "Candidate commit must be a full lowercase SHA")
    base = f"/repos/{repository}/actions/runs/{run_id}"
    phase("source_attempt")
    run = github.json(f"{base}/attempts/{attempt}")
    require(run.get("id") == run_id and run.get("run_attempt") == attempt, "Source run attempt does not match")
    require(run.get("status") == "completed" and run.get("conclusion") == "failure", "Source attempt must be a completed failed run")
    require(run.get("path") == WORKFLOW_PATH and run.get("head_branch") == "main", "Source must be the main neutral-edge-cutover workflow")
    require((run.get("repository") or {}).get("full_name") == repository
            and (run.get("head_repository") or {}).get("full_name") == repository,
            "Source run must belong to this repository, including its head repository")
    require(run.get("head_sha") == commit, "Candidate commit does not match the source run")
    phase("source_jobs")
    jobs = paged_rows(github, f"{base}/attempts/{attempt}/jobs", "jobs")
    selected = [job for job in jobs if job.get("name") == "prepare_release"]
    require(len(selected) == 1, "Source must have one prepare_release job")
    job = selected[0]
    require(job.get("status") == "completed" and job.get("conclusion") in {"failure", "success"},
            "Source preparation must have completed before recovery")
    by_name = source_steps(job)
    if job["conclusion"] == "success":
        evidence = verify_failed_cutover(jobs, job, by_name)
    else:
        require(all(other is job or other.get("conclusion") in {"skipped", "success"} for other in jobs), "Another source job failed")
        require(not any(other is not job and other.get("conclusion") == "success" and "cutover" in str(other.get("name", "")) for other in jobs), "Source run already completed a cutover")
        audit = by_name.get(AUDIT_STEP, {})
        require(audit.get("conclusion") == "failure", "Source did not fail at the shadow HTTP audit")
        audit_number = audit["number"]
        for name in REQUIRED_STEPS:
            step = by_name.get(name, {})
            require(step.get("conclusion") == "success" and step["number"] < audit_number,
                    f"Source prerequisite did not succeed: {name}")
        require(all(step.get("conclusion") not in {"failure", "cancelled", "timed_out"}
                    or step["number"] >= audit_number for step in by_name.values()),
                "Source failed before shadow audit")
        evidence = {"source_failure_phase": "shadow_http_audit", "source_rollback_verified": False}
    phase("source_logs")
    logs = github.bytes(f"/repos/{repository}/actions/jobs/{int(job['id'])}/logs").decode("utf-8")
    upload_started = by_name[REQUIRED_STEPS[2]].get("started_at", "")
    require(bool(re.fullmatch(r"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d(?:\.\d+)?Z", upload_started)), "Source upload step has no trusted timestamp")
    identity_logs = "\n".join(line for line in logs.splitlines()
                              if re.match(r"\d{4}-\d\d-\d\dT", line) and line[:19] >= upload_started[:19])
    # Remove only runner decoration; source commands containing shell variables
    # cannot satisfy the literal identity assignments below.
    logs = re.sub(r"\x1b\[[0-9;]*m", "", logs)
    logs = re.sub(r"(?m)^\d{4}-\d\d-\d\dT[^ ]+ +", "", logs)
    return run, logs, identity_logs, evidence


def log_values(logs: str, names: tuple[str, ...], pattern: str) -> set[str]:
    names_pattern = "|".join(re.escape(name) for name in names)
    return set(re.findall(rf"(?m)(?<![A-Za-z0-9_])(?:{names_pattern})\s*[:=]\s*[\"']?({pattern})(?=[\"'\s]|$)", logs))


def verify_logged_identity(logs: str, *, slot: str, release: str, tree: str, commit: str, previous: dict[str, Any]) -> None:
    require(log_values(logs, ("NEUTRAL_OPERATION",), "[a-z][a-z-]*") == {"migrate"},
            "Only a prepared migrate candidate can be resumed")
    for label, names, pattern, expected in (
        ("slot", ("static_slot", "SHADOW_STATIC_SLOT"), "[ab]", slot),
        ("release", ("STATIC_RELEASE", "release_id"), "[0-9a-f]{32}", release),
        ("tree", ("STATIC_TREE_SHA256", "SHADOW_STATIC_TREE", "CANDIDATE_STATIC_TREE"), "[0-9a-f]{64}", tree),
        ("commit", ("CANDIDATE_COMMIT_SHA",), "[0-9a-f]{40}", commit),
        ("previous slot", ("previous_slot", "ACTIVE_STATIC_SLOT"), "[ab]", previous["slot"]),
        ("previous release", ("PREVIOUS_STATIC_RELEASE", "previous_release"), "[0-9a-f]{32}", previous["release_id"]),
    ):
        require(log_values(logs, names, pattern) == {expected}, f"Source log {label} identity is missing or inconsistent")
    previous_trees = log_values(logs, ("PREVIOUS_STATIC_TREE", "previous_tree"), "[0-9a-f]{64}")
    require(not previous_trees or previous_trees == {previous["tree_sha256"]}, "Source log previous tree does not match")


def publication_mode(logs: str) -> str:
    values = set(re.findall(r"(?m)^core_locale_publication_mode=([a-z-]+)\s*$", logs))
    require(not values or values in ({"retained"}, {"translated"}),
            "Source core locale publication mode is invalid or inconsistent")
    return next(iter(values)) if values else "translated"


def source_proof_logged(logs: str) -> bool:
    lines = re.findall(r"(?m)^chinese_locale_source_sha256=([^\r\n]*)$", logs)
    require(not lines or len(set(lines)) == 1 and re.fullmatch(r"[0-9a-f]{64}", lines[0]) is not None,
            "Chinese source proof log identity is invalid")
    return bool(lines)


def diagnostic_names(mode: str, *, source_proof: bool = False) -> tuple[str, ...]:
    require(mode in {"translated", "retained"}, "Core locale publication mode is invalid")
    require(not source_proof or mode == "translated", "Retained release cannot claim a fresh locale source proof")
    return RETENTION_DIAGNOSTICS if mode == "retained" else DIAGNOSTICS + ((SOURCE_PROOF,) if source_proof else ())


def download_diagnostics(github: Any, repository: str, run_id: int, attempt: int, destination: Path,
                         *, mode: str = "translated", source_proof: bool = False) -> None:
    expected_names = set(diagnostic_names(mode, source_proof=source_proof))
    name = f"neutral-translation-diagnostics-{run_id}-{attempt}"
    phase("diagnostic_artifact_metadata")
    artifacts = paged_rows(github, f"/repos/{repository}/actions/runs/{run_id}/artifacts", "artifacts")
    matches = [artifact for artifact in artifacts if artifact.get("name") == name and not artifact.get("expired")]
    require(len(matches) == 1, "Source diagnostics artifact is missing, expired, or ambiguous")
    artifact = matches[0]
    workflow_run = artifact.get("workflow_run") or {}
    require(not workflow_run or workflow_run.get("id") == run_id, "Diagnostics artifact belongs to another run")
    require(type(artifact.get("id")) is int and artifact["id"] > 0, "Diagnostics artifact id is invalid")
    require(type(artifact.get("size_in_bytes")) is int
            and 0 < artifact["size_in_bytes"] <= MAX_ARTIFACT_DOWNLOAD_BYTES,
            "Diagnostics artifact download size is invalid or exceeds its byte bound")
    phase("diagnostic_artifact_download")
    data = github.artifact_bytes(f"/repos/{repository}/actions/artifacts/{artifact['id']}/zip",
                                 size_in_bytes=artifact["size_in_bytes"])
    required: dict[str, bytes] = {}
    expanded_bytes = 0
    try:
        from private_release_evidence import diagnostic_payload
        data = diagnostic_payload(data, run_id, attempt)
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            for item in archive.infolist():
                publisher.safe_relative_path(item.filename.rstrip("/"))
                require(not ((item.external_attr >> 16) & 0o170000) == 0o120000, "Diagnostic archive contains a symbolic link")
                if item.is_dir():
                    continue
                name = Path(item.filename).name
                if name not in DIAGNOSTIC_MAX_BYTES:
                    continue
                require(name in expected_names, "Source diagnostics mix retained and fresh translation evidence")
                require(name not in required, f'Diagnostic archive contains duplicate required entry: {name}')
                maximum = DIAGNOSTIC_MAX_BYTES[name]
                require(0 < item.file_size <= maximum,
                        f'Diagnostic archive entry exceeds expanded byte bound: {name} bytes={item.file_size} limit={maximum}')
                expanded_bytes += item.file_size
                require(expanded_bytes <= MAX_DIAGNOSTICS_EXPANDED_BYTES,
                        'Diagnostic archive exceeds total expanded byte bound')
                with archive.open(item) as stream:
                    body = stream.read(maximum + 1)
                require(len(body) == item.file_size and len(body) <= maximum,
                        f'Diagnostic archive entry length differs: {name}')
                required[name] = body
    except (zipfile.BadZipFile, ValueError) as error:
        raise ResumeError("Source diagnostics archive is invalid") from error
    require(set(required) == expected_names, "Source diagnostics artifact is incomplete")
    for name, body in required.items():
        write_local(destination, name, body)


def local_target(root: Path, relative: str) -> Path:
    relative = publisher.safe_relative_path(relative)
    root = root.resolve()
    target = root / relative
    require(target.resolve().is_relative_to(root) and not target.is_symlink(), "Local output contains a symbolic or escaping path")
    current = target.parent
    while current != root:
        require(not current.is_symlink(), "Local output parent is a symbolic link")
        current = current.parent
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


def write_local(root: Path, relative: str, body: bytes) -> None:
    target = local_target(root, relative)
    descriptor_fd, name = tempfile.mkstemp(prefix=".resume-", suffix=".tmp", dir=target.parent)
    temporary = Path(name)
    try:
        with os.fdopen(descriptor_fd, "wb") as output:
            output.write(body)
        require(local_target(root, relative) == target, "Local output path changed during recovery")
        os.replace(temporary, target)
    finally:
        temporary.unlink(missing_ok=True)


def bounded_results(items: Iterable[Any], verify: Callable[[Any], Any], *, workers: int) -> Iterator[Any]:
    """Keep at most one submitted task per worker, including on early failure."""
    require(type(workers) is int and 1 <= workers <= 32, "Recovery worker count is invalid")
    remaining = iter(items)
    sentinel = object()
    with ThreadPoolExecutor(max_workers=workers) as pool:
        pending = set()
        try:
            for _ in range(workers):
                item = next(remaining, sentinel)
                if item is sentinel:
                    break
                pending.add(pool.submit(verify, item))
            while pending:
                done, pending = wait(pending, return_when=FIRST_COMPLETED)
                while done:
                    future = done.pop()
                    result = future.result()
                    del future
                    yield result
                    item = next(remaining, sentinel)
                    if item is not sentinel:
                        pending.add(pool.submit(verify, item))
        finally:
            for future in pending:
                future.cancel()


def assert_no_incomplete(client: Any, bucket: str, slot: str) -> None:
    try:
        client.head_object(Bucket=bucket, Key=publisher.incomplete_key(slot))
    except Exception as error:
        if publisher.upload_error_code(error) in {"404", "nosuchkey", "notfound"} or isinstance(error, KeyError):
            return
        raise
    raise ResumeError("Candidate slot has an incomplete marker")


def read_pinned_manifest(client: Any, bucket: str, identity: dict[str, Any]) -> dict[str, Any]:
    """Bind bounded R2 reads to a captured release, never the mutable live URL."""
    slot = identity["slot"]
    assert_no_incomplete(client, bucket, slot)
    try:
        manifest = publisher.valid_manifest(read_bounded_json_object(client, bucket, publisher.manifest_key(slot)), slot)
    except (RuntimeError, ValueError, TypeError) as error:
        raise ResumeError(f"Pinned slot manifest cannot be read: {slot}: {error}") from error
    require(manifest is not None and all(manifest[field] == identity[field] for field in ("slot", "release_id", "tree_sha256")),
            f"Pinned slot manifest identity does not match: {slot}")
    files = manifest["files"]
    require(bool(files) and static_tree_sha256(files) == identity["tree_sha256"], f"Pinned slot manifest tree digest does not match: {slot}")
    require(manifest.get("total_bytes") == sum(int(row["size"]) for row in files.values()),
            f"Pinned slot manifest byte count does not match: {slot}")
    return manifest


def read_pinned_app(client: Any, bucket: str, manifest: dict[str, Any]) -> bytes:
    descriptor = manifest["files"].get("assets/app.js")
    require(isinstance(descriptor, dict), "Pinned release is missing its Chinese app")
    try:
        return read_verified_candidate_body(client, bucket, publisher.slot_prefix(manifest["slot"]) + "assets/app.js",
                                            descriptor, maximum=MAX_APP_BUNDLE_BYTES)
    except (RuntimeError, ValueError, TypeError) as error:
        raise ResumeError(f"Pinned Chinese app failed verification: {error}") from error


def validate_remote_slot(client: Any, bucket: str, slot: str, release: str, tree: str, *, workers: int = 16) -> dict[str, Any]:
    assert_no_incomplete(client, bucket, slot)
    manifest = publisher.valid_manifest(publisher.read_json_object(client, bucket, publisher.manifest_key(slot)), slot)
    require(manifest is not None and manifest["release_id"] == release and manifest["tree_sha256"] == tree, "Candidate slot manifest identity does not match")
    files = manifest["files"]
    require(bool(files) and static_tree_sha256(files) == tree, "Candidate manifest tree digest does not match its descriptors")
    require(manifest.get("total_bytes") == sum(int(row["size"]) for row in files.values()), "Candidate manifest byte count does not match")
    prefix = publisher.slot_prefix(slot)
    listed = publisher.list_objects(client, bucket, prefix)
    require(listed == {prefix + relative: int(row["size"]) for relative, row in files.items()}, "Candidate object tree differs from its committed manifest")
    progress = publisher._PublishProgress("resume_verify_metadata", objects=len(files), workers=workers)
    def verify_metadata(row: tuple[str, dict[str, Any]]) -> tuple[str, bool]:
        relative, descriptor = row
        return relative, publisher.remote_object_matches_descriptor(client, bucket, prefix + relative, descriptor)
    for count, (relative, matches) in enumerate(bounded_results(files.items(), verify_metadata, workers=workers), 1):
        require(matches, f"Candidate object metadata does not match: {relative}")
        progress.update(count)
    progress.finish(verified=len(files))
    runtime = publisher.valid_runtime_manifest(publisher.read_json_object(client, bucket, publisher.runtime_manifest_key(release)), release)
    require(runtime is not None, "Candidate immutable runtime manifest is invalid")
    reference = {key: runtime[key] for key in ("schema_version", "release_id", "prefix", "tree_sha256")}
    require(manifest.get("runtime_data") == reference, "Candidate runtime reference differs from its immutable manifest")
    require(set(runtime["files"]) == {Path(path).name for path in publisher.DEFAULT_RUNTIME_PATHS},
            "Candidate immutable runtime file inventory is unexpected")
    for path in publisher.DEFAULT_RUNTIME_PATHS:
        descriptor = runtime["files"][Path(path).name]
        require(all(descriptor.get("public_projection", descriptor)[field] == (files.get(path) or {}).get(field) for field in ("sha256", "size")),
                "Candidate immutable runtime content differs from the static candidate")
    for filename, descriptor in runtime["files"].items():
        metadata = client.head_object(Bucket=bucket, Key=runtime["prefix"] + filename)
        require(publisher.runtime_object_matches(metadata, descriptor, release), "Candidate immutable runtime object does not match")
    return manifest


def read_candidate_object(client: Any, bucket: str, key: str, descriptor: dict[str, Any], *, maximum: int | None = None) -> bytes:
    """Read without multiplying SDK retries; retain exact manifest verification."""
    size = descriptor["size"]
    require(type(size) is int and size >= 0 and (maximum is None or size <= maximum),
            f"Candidate object exceeds its byte size bound: {key}")
    try:
        # Empty static objects are valid; the exact length and checksum below
        # still reject any unexpected byte returned within this minimal bound.
        body = read_r2_bytes(client, bucket, key, maximum=max(1, size))
    except Exception as error:
        code = publisher.upload_error_code(error)
        raise ResumeError(f"Candidate object read failed: {key}; code={code or type(error).__name__}") from error
    require(len(body) == size and hashlib.sha256(body).hexdigest() == descriptor["sha256"],
            f"Candidate downloaded file differs from manifest: {key}")
    return body


def download_candidate_object(client: Any, bucket: str, key: str, descriptor: dict[str, Any],
                              root: Path, relative: str, *, maximum: int | None = None) -> None:
    """Stream one exact manifest object into place only after its hash is valid."""
    expected_size = descriptor["size"]
    require(type(expected_size) is int and expected_size >= 0
            and (maximum is None or expected_size <= maximum),
            f"Candidate object exceeds its byte size bound: {key}")
    target = local_target(root, relative)
    temporary: Path | None = None
    try:
        for attempt in range(len(r2_transport.READ_RETRY_DELAYS) + 1):
            response = None
            stream_started = False
            try:
                response = client.get_object(Bucket=bucket, Key=key)
                stream = response["Body"]
                try:
                    declared = response.get("ContentLength")
                    if declared is not None and (type(declared) is not int or declared != expected_size):
                        raise r2_transport.R2BodyError("size_mismatch")
                    descriptor_fd, name = tempfile.mkstemp(prefix=".resume-", suffix=".tmp", dir=target.parent)
                    temporary = Path(name)
                    with os.fdopen(descriptor_fd, "wb") as output:
                        digest = hashlib.sha256()
                        received = 0
                        while True:
                            stream_started = True
                            chunk = stream.read(min(r2_transport.READ_CHUNK_BYTES, expected_size - received + 1))
                            if not isinstance(chunk, bytes):
                                raise r2_transport.R2BodyError("size_invalid")
                            if not chunk:
                                break
                            received += len(chunk)
                            if received > expected_size:
                                raise r2_transport.R2BodyError("size_invalid")
                            digest.update(chunk)
                            output.write(chunk)
                        require(received == expected_size and digest.hexdigest() == descriptor["sha256"],
                                f"Candidate downloaded file differs from manifest: {key}")
                finally:
                    close = getattr(stream, "close", None)
                    if close is not None:
                        close()
                # Recheck the destination before replacing it. A failed or
                # interrupted read never leaves a partial public file.
                require(local_target(root, relative) == target, "Local output path changed during recovery")
                os.replace(temporary, target)
                temporary = None
                return
            except Exception as error:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
                    temporary = None
                if (attempt == len(r2_transport.READ_RETRY_DELAYS) or not stream_started
                    or not r2_transport.retryable_stream_error(error)
                    or r2_transport.request_retry_count(error) not in {None, 0}
                    or r2_transport.sdk_retry_count(response) not in {None, 0}):
                    if isinstance(error, ResumeError):
                        raise
                    code = publisher.upload_error_code(error)
                    raise ResumeError(f"Candidate object read failed: {key}; code={code or type(error).__name__}") from error
                r2_transport.time.sleep(r2_transport.READ_RETRY_DELAYS[attempt]
                                        + r2_transport.random.uniform(0, r2_transport.READ_RETRY_JITTER))
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)
    raise AssertionError("Unreachable candidate download retry state")


def download_candidate_files(client: Any, bucket: str, manifest: dict[str, Any], site_dir: Path, *, workers: int = 16,
                             mode: str = "translated", source_receipt: Path | None = None) -> set[str]:
    diagnostic_names(mode)
    files = manifest["files"]
    prefix = publisher.slot_prefix(manifest["slot"])
    downloaded: set[str] = set()
    def fetch_one(relative: str, *, maximum: int | None = None) -> str:
        require(relative in files, f"Candidate audit file is absent from manifest: {relative}")
        descriptor = files[relative]
        download_candidate_object(client, bucket, prefix + relative, descriptor, site_dir, relative, maximum=maximum)
        return relative
    try:
        downloaded.add(fetch_one("data/i18n/manifest.json", maximum=MAX_LOCALE_MANIFEST_BYTES))
        def resolve_locale_shard(row: dict[str, Any]) -> bytes:
            relative = row["path"]
            descriptor = files.get(relative)
            require(isinstance(descriptor, dict) and descriptor.get("size") == row["byte_size"]
                    and descriptor.get("sha256") == row["sha256"],
                    f"Candidate locale source shard differs from committed manifest: {relative}")
            body = read_candidate_object(client, bucket, prefix + relative, descriptor,
                                         maximum=MAX_LOCALE_MANIFEST_BYTES)
            write_local(site_dir, relative, body)
            downloaded.add(relative)
            return body
        locale_manifest = parse_locale_manifest((site_dir / "data/i18n/manifest.json").read_bytes(),
                                                shard_resolver=resolve_locale_shard)
    except (LocaleManifestError, ResumeError) as error:
        raise ResumeError(f"Candidate locale manifest is invalid: {error}") from error
    require(locale_manifest.get("quality_gate_version") == 3 and set(locale_manifest.get("locales", [])) == set(LOCALES),
            "Candidate locale coverage is incomplete")
    try:
        validate_translation_resolution(locale_manifest, LOCALES)
    except LocaleManifestError as error:
        raise ResumeError(f"Candidate locale coverage is incomplete: {error}") from error
    if source_receipt is not None:
        from restore_published_chinese_source import source_receipt as read_source_receipt
        require(mode == "translated", "Retained release cannot change locale source policy")
        core = read_source_receipt(source_receipt)["core_locales"]
        scope = "incremental" if core["translation_scope"] == "incremental" else "release"
        require(locale_manifest.get("translation_scope") == scope
                and all((locale_manifest.get("index_policy") or {}).get(key) == core["index_policy"].get(key)
                        for key in ("mode", "default", "index_start_date", "allowlist_count")),
                "Candidate follow-up policy differs from its proven published source")
    elif mode == "translated":
        require(locale_manifest.get("translation_scope") == "incremental" and
                (locale_manifest.get("index_policy") or {}).get("mode") == "incremental-publication-cutoff",
                "Candidate is not an incremental locale release")
    wanted = set(PUBLIC_PATHS)
    if source_receipt is not None and "data/i18n/history-release.json" in files:
        wanted.add("data/i18n/history-release.json")
    if mode == "retained":
        from retain_published_core_locales import selected_paths
        wanted.update(selected_paths(files))
        # Legacy published manifests can bind the Chinese lazy asset without
        # declaring application routes. Retention still rebinds and verifies it.
        if isinstance(locale_manifest.get("lazy_javascript_assets"), dict) and "zh-Hans" in locale_manifest["lazy_javascript_assets"]:
            wanted.add("assets/newsfeed-app.js")
    if 'data/english-commentary/assembly.json' in files or any(relative.startswith('en/') for relative in files):
        from portal_english_commentary import PREFIX
        from portal_english_publication import ASSEMBLY, read_static_assembly
        from portal_extended_r2 import R2Store
        english = read_static_assembly(R2Store(client, bucket, PREFIX),
                    {key: manifest[key] for key in ('slot', 'release_id', 'tree_sha256')})
        require(english is not None, 'English recovery has untracked public pages')
        wanted.update((ASSEMBLY, *english['public_files']))
        wanted.update(relative for relative in files if relative.startswith('assets/english-commentary.') or
                      relative in {'assets/extended-locales.js', 'assets/extended-locales.css'})
    if 'data/extended-locales/assembly.json' in files:
        from verify_prepared_static_slot import verify_extended_static_tree
        from portal_extended_locales import ORIGIN
        capture_lock = threading.Lock()
        def capture_extended(relative: str, body: bytes) -> None:
            # The verifier checks each body's committed length/hash before
            # handing it off. Persist it atomically rather than GET it again.
            write_local(site_dir, relative, body)
            with capture_lock:
                downloaded.add(relative)
        extended = verify_extended_static_tree(client, bucket, prefix, files, origin=ORIGIN,
                                               on_verified_body=capture_extended)
        wanted.update(('data/extended-locales/assembly.json', 'sitemap-extended.xml'))
        for locale in extended['locales']:
            wanted.add(f'sitemap-extended-{locale}.xml')
            wanted.update(relative for relative in files if relative.startswith(locale + '/'))
    try:
        routes = declared_checks(locale_manifest) or []
    except RouteVerificationError as error:
        raise ResumeError(f"Candidate locale routes are invalid: {error}") from error
    for route in routes:
        relative = publisher.safe_relative_path(route["path"])
        descriptor = files.get(relative)
        require(isinstance(descriptor, dict) and descriptor.get("size") == route["byte_size"]
                and descriptor.get("sha256") == route["sha256"],
                f"Candidate locale route descriptor differs from the committed static manifest: {relative}")
        wanted.add(relative)
    paths = locale_manifest.get("required_paths")
    require(isinstance(paths, list) and all(isinstance(path, str) for path in paths), "Locale required paths are invalid")
    wanted.update(publisher.safe_relative_path(path) for path in paths)
    expected_count = locale_manifest.get("html_page_count")
    require(isinstance(expected_count, int) and expected_count > 0, "Locale HTML count is invalid")
    for locale in LOCALES:
        locale_pages = {relative for relative in files if relative.startswith(locale + "/") and relative.endswith(".html")}
        require(len(locale_pages) == expected_count, f"Locale HTML inventory differs from manifest: {locale}")
        wanted.update(locale_pages)
        wanted.update(relative[len(locale) + 1:] for relative in locale_pages)
    require(wanted.issubset(files), "Candidate is missing an audit or public artifact file")
    download_workers = min(workers, DOWNLOAD_WORKERS)
    progress = publisher._PublishProgress("resume_download", objects=len(wanted), workers=download_workers)
    for relative in bounded_results(sorted(wanted - downloaded), fetch_one, workers=download_workers):
        downloaded.add(relative)
        progress.update(len(downloaded))
    progress.finish(downloaded=len(downloaded))
    return downloaded


def validate_retention_proof(directory: Path, logs: str, previous: dict[str, Any],
                             active_manifest: dict[str, Any], candidate: dict[str, Any]) -> None:
    from retain_published_core_locales import MANIFEST, checked_manifest, retained_html_proofs, selected_paths
    require(publication_mode(logs) == "retained", "Source retention mode is not attested")
    proofs = {}
    for name, label in (("locale-retention.json", "retention_receipt_sha256"),
                        ("locale-retention-active-manifest.json", "retention_active_manifest_sha256")):
        raw = (directory / name).read_bytes()
        expected = hashlib.sha256(raw).hexdigest()
        require(set(re.findall(rf"(?m)^{label}=([0-9a-f]{{64}})\s*$", logs)) == {expected},
                f"Source log does not attest {label}")
        proofs[name] = decode_json(raw, name)
    receipt = proofs["locale-retention.json"]
    require(receipt.get("schema_version") == 1 and receipt.get("kind") == "published-core-locales"
            and receipt.get("provider_requests") == 0, "Retention receipt is invalid")
    require(receipt.get("source_state") == previous, "Retained source state differs from captured previous release")
    original = checked_manifest(proofs["locale-retention-active-manifest.json"], previous)
    require(original == active_manifest, "Retained active manifest differs from the pinned previous manifest")
    paths = selected_paths(original["files"])
    require(receipt.get("retained_files") == len(paths) and selected_paths(candidate["files"]) == paths,
            "Retained candidate inventory differs from the previous release")
    html_proofs = retained_html_proofs(receipt, original)
    # Proof-backed HTML may have the approved composer's new language links.
    # Restore still verifies the committed candidate bytes, then validates the
    # normalized source digest and exact assembled cluster before readiness.
    for relative in paths - {MANIFEST} - html_proofs.keys():
        require(all(candidate["files"][relative].get(key) == original["files"][relative].get(key)
                    for key in ("size", "sha256")), f"Retained candidate descriptor changed: {relative}")
    try:
        raw = base64.b64decode(receipt["source_manifest_b64"], validate=True)
    except (ValueError, KeyError, TypeError) as error:
        raise ResumeError("Retained source manifest proof is invalid") from error
    old = original["files"].get(MANIFEST, {})
    require(0 < len(raw) <= MAX_LOCALE_MANIFEST_BYTES and len(raw) == old.get("size")
            and hashlib.sha256(raw).hexdigest() == old.get("sha256"),
            "Retained source manifest proof differs from the previous release")


def validate_source_proof(client: Any, bucket: str, directory: Path, logs: str, origin: str,
                          previous: dict[str, Any], active_manifest: dict[str, Any]) -> Path:
    from restore_published_chinese_source import read_core_policy, source_receipt
    path = directory / SOURCE_PROOF
    raw = path.read_bytes()
    require(source_proof_logged(logs) and
            re.findall(r"(?m)^chinese_locale_source_sha256=([0-9a-f]{64})$", logs)[0] == hashlib.sha256(raw).hexdigest(),
            "Source log does not attest the Chinese locale source proof")
    receipt = source_receipt(path)
    require(receipt.get("source_state") == previous and receipt.get("site_origin") == origin.rstrip("/")
            and receipt.get("source_tree_sha256") == previous["tree_sha256"]
            and receipt.get("source_file_count") == active_manifest["file_count"]
            and receipt.get("provider_requests") == 0 and receipt.get("remote_mutations") == 0,
            "Chinese locale source proof differs from the pinned previous release")
    require(receipt["core_locales"] == read_core_policy(client, bucket, active_manifest, origin.rstrip("/")),
            "Chinese locale source policy differs from the pinned previous release")
    return path


def validate_diagnostics(directory: Path, app: bytes, logs: str, origin: str, *, active_app: bytes,
                         mode: str = "translated") -> dict[str, Any]:
    diagnostic_names(mode)
    # Each locale report can exceed 200 MiB before JSON expansion. Validate and
    # release one tree before loading the next; retain complete source files.
    if mode == "translated":
        preflight = decode_json((directory / "locale-preflight-diagnostics.json").read_bytes(), "locale-preflight-diagnostics.json")
        require(preflight.get("status") == "passed" and preflight.get("preflight_only") is True, "Source locale preflight did not pass")
        del preflight
        full = decode_json((directory / "locale-full-diagnostics.json").read_bytes(), "locale-full-diagnostics.json")
        require(full.get("status") == "passed" and full.get("ready") is True and not full.get("preflight_only")
                and not full.get("stop_reason") and full.get("pending_repair_count", 0) == 0, "Source locale build is not ready")
        del full
    report = decode_json((directory / "chinese-parity.json").read_bytes(), "chinese-parity.json")
    require(report.get("schema_version") == 1 and report.get("kind") == parity.VERIFY_KIND
            and report.get("site_origin") == origin.rstrip("/"), "Source Chinese parity identity is invalid")
    parity._verify_digest(report, label="Source Chinese parity report")
    require(bool(publisher.SHA256_PATTERN.fullmatch(str(report.get("snapshot_digest", ""))))
            and bool(publisher.SHA256_PATTERN.fullmatch(str(report.get("verified_tree_digest", "")))), "Source Chinese parity digests are invalid")
    require(report["digest"] in logs and report["verified_tree_digest"] in logs, "Source log does not attest the downloaded parity report")
    performance = decode_json((directory / "chinese-performance.json").read_bytes(), "chinese-performance.json")
    comparison = app_budget.check_budget(app, active_app)
    # The production multilingual build deliberately uses the absolute-only
    # producer contract. Preserve that evidence, then independently enforce the
    # delta budget against the captured previous release during recovery.
    require(type(performance.get("active_compared")) is bool, "Chinese performance comparison mode is invalid")
    source_expected = comparison if performance["active_compared"] else app_budget.check_budget(app)
    require(performance == source_expected, "Chinese performance report does not match uploaded app and its producer contract")
    require(performance["status"] == "passed", "Source Chinese performance check did not pass")
    require(performance["candidate_sha256"] in logs, "Source log does not attest Chinese performance")
    require(comparison["status"] == "passed", "Fresh Chinese performance comparison did not pass: " + ", ".join(comparison["violations"]))
    return {"chinese_parity_sha256": hashlib.sha256((directory / "chinese-parity.json").read_bytes()).hexdigest(),
            "publication_mode": mode, "preflight_passed": mode == "translated",
            "locale_ready": mode == "translated", "performance_passed": True,
            "performance_comparison": comparison, "source_performance_active_compared": performance["active_compared"]}


def resume_candidate(*, github: Any, client: Any, bucket: str, repository: str, run_id: int, run_attempt: int,
                     site_dir: Path, diagnostics_dir: Path, work_dir: Path, origin: str,
                     expected_slot: str, expected_release: str, expected_tree: str, expected_commit: str,
                     expected_previous_release: str, expected_previous_tree: str,
                     fetch_live: Callable[[str], dict[str, Any]] = live_state, workers: int = 16) -> dict[str, Any]:
    require(1 <= workers <= 32, "Resume metadata workers must be between 1 and 32")
    slot, release = publisher.validate_slot(expected_slot), publisher.validate_release(expected_release)
    require(bool(publisher.SHA256_PATTERN.fullmatch(expected_tree)), "Candidate tree is invalid")
    require(not site_dir.is_symlink() and (not site_dir.exists() or not any(site_dir.iterdir())), "Resume site directory must be empty")
    previous = decode_json((work_dir / "previous-edge-state.json").read_bytes(), "Captured previous Edge state")
    require(previous.get("schema_version") == 1 and previous.get("slot") in publisher.SLOTS
            and previous.get("release_id") == publisher.validate_release(expected_previous_release)
            and previous.get("tree_sha256") == expected_previous_tree
            and bool(publisher.SHA256_PATTERN.fullmatch(expected_previous_tree)), "Current captured state differs from the expected previous identity")
    require(slot != previous["slot"], "Cannot resume the active slot")
    run, logs, identity_logs, source_evidence = verify_source_run(github, repository, run_id, run_attempt, expected_commit)
    verify_logged_identity(identity_logs, slot=slot, release=release, tree=expected_tree, commit=expected_commit, previous=previous)
    phase("live_baseline")
    require(fetch_live(origin) == previous, "Live Edge state changed since baseline capture")
    mode = publication_mode(logs)
    has_source_proof = source_proof_logged(logs)
    download_diagnostics(github, repository, run_id, run_attempt, diagnostics_dir, mode=mode, source_proof=has_source_proof)
    phase("diagnostic_performance_preflight")
    pinned_candidate = read_pinned_manifest(client, bucket, {"slot": slot, "release_id": release, "tree_sha256": expected_tree})
    pinned_previous = read_pinned_manifest(client, bucket, previous)
    if mode == "retained":
        validate_retention_proof(diagnostics_dir, logs, previous, pinned_previous, pinned_candidate)
    source_receipt = (validate_source_proof(client, bucket, diagnostics_dir, logs, origin, previous, pinned_previous)
                      if has_source_proof else None)
    diagnostics = validate_diagnostics(diagnostics_dir, read_pinned_app(client, bucket, pinned_candidate), logs, origin,
                                       active_app=read_pinned_app(client, bucket, pinned_previous), mode=mode)
    comparison = {**diagnostics["performance_comparison"], "baseline_slot": previous["slot"],
                  "baseline_release_id": previous["release_id"], "baseline_tree_sha256": previous["tree_sha256"],
                  "source_active_compared": diagnostics["source_performance_active_compared"]}
    write_local(work_dir, "chinese-recovery-performance.json", publisher.json_bytes(comparison))
    phase("remote_slot_verification")
    manifest = validate_remote_slot(client, bucket, slot, release, expected_tree, workers=workers)
    require(manifest == pinned_candidate, "Candidate slot manifest changed after performance preflight")
    phase("candidate_file_download")
    downloaded = download_candidate_files(client, bucket, manifest, site_dir, workers=workers, mode=mode,
                                          source_receipt=source_receipt)
    if mode == "retained":
        from retain_published_core_locales import validate_retention
        phase("retained_file_verification")
        validate_retention(site_dir, diagnostics_dir / "locale-retention.json",
                           diagnostics_dir / "locale-retention-active-manifest.json")
        diagnostics.update(retention_verified=True, locale_ready=True)
    if source_receipt is not None:
        from restore_published_chinese_source import validate_followup
        phase("published_locale_continuity_verification")
        validate_followup(site_dir, source_receipt)
        diagnostics["source_snapshot_verified"] = True
    phase("final_identity_recheck")
    require(fetch_live(origin) == previous, "Live Edge state changed during candidate restore")
    assert_no_incomplete(client, bucket, slot)
    final_manifest = publisher.valid_manifest(publisher.read_json_object(client, bucket, publisher.manifest_key(slot)), slot)
    require(final_manifest == manifest, "Candidate slot manifest changed during restore")
    require(read_pinned_manifest(client, bucket, previous) == pinned_previous, "Previous slot manifest changed during restore")
    for name in diagnostic_names(mode, source_proof=has_source_proof):
        write_local(work_dir, name, (diagnostics_dir / name).read_bytes())
    result = {
        "schema_version": 1, "source_run_id": run_id, "source_run_attempt": run_attempt,
        "source_workflow": WORKFLOW_PATH, "repository": repository,
        "commit_sha": run["head_sha"], "static_release": release, "static_slot": slot,
        "static_prefix": publisher.slot_prefix(slot), "tree_sha256": expected_tree,
        "previous_slot": previous["slot"], "previous_release": previous["release_id"], "previous_tree": previous["tree_sha256"],
        "verified_remote_objects": manifest["file_count"], "downloaded_objects": len(downloaded),
        "remote_mutations": 0, **source_evidence, **diagnostics,
    }
    write_local(work_dir, "locale-resume-identity.json", publisher.json_bytes(result))
    phase("complete")
    return result


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-id", type=int, required=True)
    parser.add_argument("--run-attempt", type=int, default=1)
    parser.add_argument("--site-dir", type=Path, default=Path("_neutral_site"))
    parser.add_argument("--diagnostics-dir", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, required=True)
    for field in ("slot", "release", "tree", "commit", "previous-release", "previous-tree"):
        parser.add_argument("--expected-" + field, required=True)
    parser.add_argument("--workers", type=int, default=16)
    args = parser.parse_args()
    try:
        phase("initialize_clients")
        github = GitHubClient(publisher.require_env("GH_TOKEN"))
        client, _transfer = publisher.build_r2_client()
        result = resume_candidate(
            github=github, client=client, bucket=publisher.require_env("R2_BUCKET"),
            repository=publisher.require_env("GITHUB_REPOSITORY"), origin=publisher.require_env("LIVE_ORIGIN"),
            **vars(args),
        )
        outputs = {key: result[key] for key in ("static_slot", "static_prefix", "tree_sha256", "static_release", "commit_sha", "chinese_parity_sha256")}
        outputs["retained"] = "true" if result["publication_mode"] == "retained" else "false"
        publisher.append_github_values(os.getenv("GITHUB_OUTPUT", ""), outputs)
        publisher.append_github_values(os.getenv("GITHUB_ENV", ""), {
            "STATIC_SLOT": result["static_slot"], "STATIC_PREFIX": result["static_prefix"],
            "STATIC_RELEASE": result["static_release"], "STATIC_TREE_SHA256": result["tree_sha256"],
        })
        print(f"Prepared candidate restored: objects_verified={result['verified_remote_objects']} objects_downloaded={result['downloaded_objects']} remote_mutations=0")
        return 0
    except Exception as error:
        print(f"Locale candidate resume failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
