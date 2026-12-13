"""Read nine Beijing calendar days of MacroNotes artifact metadata, including reruns."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess
import time
from datetime import date, datetime, timedelta, timezone
from urllib.parse import urlencode

BEIJING = timezone(timedelta(hours=8))
WORKFLOW = "macronotes-daily.yml"
NAME = re.compile(r"macronotes-([0-9]{8})-([0-9a-f]{24})")


def _get(path: str) -> dict:
    for attempt in range(3):
        try:
            result = subprocess.run(
                ["gh", "api", "--method", "GET", path], check=True,
                capture_output=True, timeout=30,
            )
            payload = json.loads(result.stdout)
            if not isinstance(payload, dict):
                raise ValueError("Invalid GitHub response")
            return payload
        except (subprocess.SubprocessError, OSError, ValueError) as exc:
            if attempt == 2:
                raise RuntimeError(f"GitHub metadata request failed after 3 attempts: {path}") from exc
            time.sleep(2 ** attempt)


def _list(path: str, key: str, **filters):
    """Reject partial or changing inventories instead of treating them as empty."""
    seen = set()
    total = None
    page = 1
    while True:
        query = urlencode(dict(filters, per_page=100, page=page))
        data = _get(f"{path}?{query}")
        count, rows = data.get("total_count"), data.get(key)
        if (type(count) is not int or count < 0 or not isinstance(rows, list)
                or (total is not None and count != total)
                or (key == "workflow_runs" and count >= 1000)
                or len(rows) != min(100, count - len(seen))):
            raise RuntimeError(f"Incomplete GitHub {key} inventory")
        total = count
        for row in rows:
            item_id = row.get("id") if isinstance(row, dict) else None
            if type(item_id) is not int or item_id <= 0 or item_id in seen:
                raise RuntimeError(f"Missing or repeated GitHub {key} ID")
            seen.add(item_id)
            yield row
        if len(seen) == total:
            return
        page += 1


def find_artifacts(repo: str, today: date) -> dict[str, dict]:
    """Return raw metadata keyed by YYYYMMDD. Expired items still count as produced."""
    if not re.fullmatch(r"[A-Za-z0-9_-]+/[A-Za-z0-9_.-]+", repo) or repo.split("/")[1] in {".", ".."}:
        raise ValueError("Expected an owner/repository name")
    days = {(today - timedelta(days=i)).strftime("%Y%m%d") for i in range(9)}
    end = datetime.combine(today, datetime.min.time(), BEIJING).astimezone(timezone.utc) + timedelta(days=1)
    start = end - timedelta(days=9)
    created = f"{start:%Y-%m-%dT%H:%M:%SZ}..{end - timedelta(seconds=1):%Y-%m-%dT%H:%M:%SZ}"
    base = f"repos/{repo}/actions"
    found = {}
    runs = _list(f"{base}/workflows/{WORKFLOW}/runs", "workflow_runs", branch="main", created=created)
    for run in runs:
        if run["event"] not in {"schedule", "workflow_dispatch"} or run["head_branch"] != "main":
            continue
        if (run["path"] != f".github/workflows/{WORKFLOW}"
                or run["repository"]["full_name"].casefold() != repo.casefold()
                or run["head_repository"]["full_name"].casefold() != repo.casefold()
                or run["head_repository"]["id"] != run["repository"]["id"]):
            continue
        stamp = datetime.fromisoformat(run["created_at"].replace("Z", "+00:00"))
        if not start <= stamp < end:
            continue
        # A rerun shares its run ID with prior attempts. Do not filter by conclusion.
        for item in _list(f"{base}/runs/{run['id']}/artifacts", "artifacts"):
            match = NAME.fullmatch(item["name"])
            if not match or match[1] not in days:
                continue
            origin = item["workflow_run"]
            if (origin["id"] != run["id"] or origin["head_branch"] != "main"
                    or origin["repository_id"] != run["repository"]["id"]
                    or origin["head_repository_id"] != run["repository"]["id"]
                    or type(item["expired"]) is not bool):
                raise RuntimeError(f"Inconsistent artifact metadata for run {run['id']}")
            day = match[1]
            previous = found.get(day)
            if previous and previous["name"] != item["name"]:
                raise RuntimeError(f"Conflicting MacroNotes articles for {day}")
            if not previous or (not item["expired"], item["id"]) > (not previous["expired"], previous["id"]):
                found[day] = item
    return found


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    if not os.environ.get("GH_TOKEN"):
        parser.error("GH_TOKEN with Actions read access is required")
    try:
        items = find_artifacts(os.environ["GITHUB_REPOSITORY"], datetime.now(BEIJING).date())
        history = {day: item["name"].rsplit("-", 1)[1] for day, item in items.items()}
        args.output.write_text(json.dumps(history, sort_keys=True) + "\n", encoding="utf-8")
    except (KeyError, ValueError, TypeError, AttributeError, OSError, RuntimeError) as exc:
        parser.error(f"Cannot establish MacroNotes history: {exc}")


if __name__ == "__main__":
    main()
