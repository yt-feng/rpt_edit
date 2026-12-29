"""Read a complete, bounded latest-attempt job inventory across matrix pages."""

MAX_JOBS = 1000


class IncompleteJobs(ValueError):
    pass


# The REST API exposes job display names. Keep internal IDs stable for
# consumers of retained attempts and check-suite fallback records.
_DISPLAY_JOBS = {
    "Upload drafts": "upload-wechat-drafts",
    "Upload source drafts": "push-xhs-notes-wechat-drafts",
    "Upload translated drafts": "push-portal-translated-wechat-drafts",
}


def named_steps(steps, aliases):
    """Apply only explicitly recognized names, preserving chronology and evidence."""
    if not isinstance(steps, list):
        return steps
    out = []
    seen = {}
    for step in steps:
        value = step.get("name") if isinstance(step, dict) else None
        if isinstance(value, str):
            name = aliases.get(value, value)
            if name in seen and seen[name] != value:
                raise IncompleteJobs("Conflicting names for the same step")
            seen[name] = value
            if name != value:
                step = dict(step, name=name)
        out.append(step)
    return out


def named_jobs(rows, step_aliases=None):
    """Use exact IDs for known jobs and keep every attempt and status intact."""
    if not isinstance(rows, list):
        return rows
    out = []
    seen = {}
    for row in rows:
        if isinstance(row, dict):
            value = row.get("name")
            if isinstance(value, str):
                name = _DISPLAY_JOBS.get(value, value)
                if name in seen and seen[name] != value:
                    raise IncompleteJobs("Conflicting names for the same job")
                seen[name] = value
                if name != value:
                    row = dict(row, name=name)
            if step_aliases and "steps" in row:
                row = dict(row, steps=named_steps(row["steps"], step_aliases))
        out.append(row)
    return out


def latest_jobs(get, run_path):
    endpoint = run_path + "/jobs?filter=latest&per_page=100"
    rows = []
    total = None
    for page in range(1, MAX_JOBS // 100 + 1):
        data = get(endpoint if page == 1 else f"{endpoint}&page={page}")
        count, batch = data.get("total_count"), data.get("jobs")
        if (type(count) is not int or not 0 <= count <= MAX_JOBS
                or (total is not None and total != count) or not isinstance(batch, list)
                or len(batch) != min(100, count - len(rows))):
            raise IncompleteJobs("Incomplete or changing GitHub job inventory")
        total = count
        rows.extend(batch)
        if len(rows) == total:
            if page > 1:
                ids = [row.get("id") for row in rows]
                if any(type(value) is not int or value <= 0 for value in ids) or len(set(ids)) != total:
                    raise IncompleteJobs("Invalid or repeated job across GitHub pages")
            return {"total_count": total, "jobs": rows}
    raise IncompleteJobs("GitHub job inventory exceeded the page limit")


def jobs_from_checks(github, run, *, hydrate):
    """Reconstruct the same run inventory when GitHub cannot list Actions jobs."""
    def require(valid, message):
        if not valid:
            raise IncompleteJobs(message)

    suite = run["check_suite_id"]
    base = f"check-suites/{suite}/check-runs?filter=latest&per_page=100"
    checks = []
    total = None
    for page in range(1, 11):
        result = github.api(f"{base}&page={page}")
        total = result["total_count"] if total is None else total
        require(total == result["total_count"] and len(result["check_runs"]) == min(100, total - len(checks)),
                "incomplete check inventory")
        checks.extend(result["check_runs"])
        if len(checks) == total:
            break
    require(checks and len(checks) == total, "incomplete check inventory")
    jobs = []
    for check in checks:
        job_id = check["id"]
        url = f"https://github.com/{github.repository}/actions/runs/{run['id']}/job/{job_id}"
        require(check["app"]["slug"] == "github-actions" and check["details_url"] == url
                and check["check_suite"]["id"] == suite and check["head_sha"] == run["head_sha"],
                "unexpected source check")
        job = dict(id=job_id, name=check["name"], status=check["status"], conclusion=check["conclusion"],
                   run_id=run["id"], head_sha=check["head_sha"])
        if hydrate(job):
            detail = github.api(f"actions/jobs/{job_id}")
            require(all(detail.get(key) == value for key, value in job.items()), "job and check disagree")
            job = detail
        jobs.append(job)
    require(len({job["id"] for job in jobs}) == total, "duplicate check")
    return jobs
