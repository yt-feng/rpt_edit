"""Read a complete, bounded latest-attempt job inventory across matrix pages."""

MAX_JOBS = 1000


class IncompleteJobs(ValueError):
    pass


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
