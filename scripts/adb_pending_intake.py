"""Keep throttled, in-window ADB RSS items until their translated handoff is durable."""
from __future__ import annotations

from datetime import date, datetime, time, timedelta, timezone
from email.utils import parsedate_to_datetime
import json
from pathlib import Path
import re
from urllib.parse import urlsplit


BEIJING = timezone(timedelta(hours=8))
PAGE = re.compile(r"https://www\.adb\.org/(?:adbi/)?publications/[a-z0-9-]+")
MAX_PENDING = 1000


def moment(text):
    value = datetime.fromisoformat(text)
    if value.tzinfo is None:
        raise ValueError("ADB intake timestamps require a timezone")
    return value


def validate(guid, row):
    if (not re.fullmatch(r"[1-9][0-9]{0,11}", guid)
            or set(row) != {"source_url", "title", "published", "observed_at", "since_days", "run_id"}
            or not PAGE.fullmatch(row["source_url"]) or not isinstance(row["title"], str)
            or not 0 < len(row["title"]) <= 2048 or type(row["since_days"]) is not int
            or not 0 <= row["since_days"] <= 3660 or not re.fullmatch(r"[0-9]{0,24}", row["run_id"])):
        raise ValueError("Invalid ADB pending publication identity")
    published = datetime.combine(date.fromisoformat(row["published"]), time.min, timezone.utc)
    observed = moment(row["observed_at"])
    if not observed - timedelta(days=row["since_days"]) <= published <= observed:
        raise ValueError("ADB item was outside its original discovery window")


def delivered(guid, row, seen):
    if not seen:
        return False
    # Replays of older manifests can record only the publication alias.
    # Resolve it before taking the retry slice, using the fetcher's exact key.
    from fetch_institution_latest_pdfs import recovered_publication_key, short_hash
    key = "adb:" + guid
    alias = recovered_publication_key("adb", row["source_url"], row["published"], short_hash(key))
    return any(seen.get(identity, {}).get("status") in {"downloaded", "duplicate_pdf"}
               for identity in (key, alias))


class AdbIntake:
    def __init__(self, path: Path, seen: dict, now: datetime, run_id=""):
        self.path, self.now, self.run_id = path, now, run_id
        self.retry_at = None
        self.items = {}
        if not path.exists():
            return
        if path.is_symlink() or path.stat().st_size > 4 * 1024 * 1024:
            raise ValueError("Invalid ADB queue file")
        data = json.loads(path.read_text())
        if (set(data) != {"schema", "institution", "retry_at", "items"} or type(data["schema"]) is not int
                or data["schema"] != 1 or data["institution"] != "adb" or not isinstance(data["items"], dict)
                or len(data["items"]) > MAX_PENDING):
            raise ValueError("Invalid ADB queue")
        if data["retry_at"] and moment(data["retry_at"]) > now:
            self.retry_at = moment(data["retry_at"])
        for guid, row in data["items"].items():
            validate(guid, row)
            # Only the seen state loaded from the last successful handoff
            # retires an item. A provisional download in this run never does.
            if not delivered(guid, row, seen):
                self.items[guid] = row

    def rate_limit(self, response, *args, **kwargs):
        if response.status_code != 429 or urlsplit(response.url).hostname != "www.adb.org":
            return
        observed = datetime.now(timezone.utc)
        next_day = observed.astimezone(BEIJING).date() + timedelta(days=1)
        next_run = datetime.combine(next_day, time.min, BEIJING)
        header = response.headers.get("Retry-After", "").strip()
        try:
            suggested = (observed + timedelta(seconds=int(header)) if header.isdecimal()
                         else parsedate_to_datetime(header))
            if suggested.tzinfo:
                next_run = max(next_run, suggested)
        except (ValueError, TypeError, OverflowError):
            pass
        self.retry_at = max(next_run, self.retry_at or next_run)
        self.save()

    def remember(self, item, since_days):
        guid = item["guid"]
        if guid in self.items:
            return
        if len(self.items) >= MAX_PENDING:
            raise ValueError("ADB queue capacity exceeded")
        row = dict(source_url=item["source_url"], published=item["date"], title=item["title"],
                   observed_at=self.now.isoformat(), since_days=since_days, run_id=self.run_id)
        validate(guid, row)
        self.items[guid] = row
        self.save()

    def merge(self, discovered, limit):
        selected = list(self.items.items())[:limit]
        pending = [dict(title=row["title"], guid=guid, date=row["published"], source_url=row["source_url"],
                        scrape_url=row["source_url"], pdf_candidates=[]) for guid, row in selected]
        return pending + [item for item in discovered if item["guid"] not in self.items]

    def rotate(self, guid):
        if guid in self.items:
            self.items[guid] = self.items.pop(guid)

    def save(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(dict(schema=1, institution="adb", retry_at=self.retry_at.isoformat() if self.retry_at else "",
                                       items=self.items), ensure_ascii=False, indent=2) + "\n")
        tmp.replace(self.path)


if __name__ == "__main__":
    import sys
    path = Path(sys.argv[1])
    if not path.is_file():
        raise SystemExit("ADB queue file missing")
    AdbIntake(path, {}, datetime.now(timezone.utc))
