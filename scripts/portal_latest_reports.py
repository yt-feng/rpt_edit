#!/usr/bin/env python3
"""Index newly dated public reports without modifying catalog or delivery routes."""
from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import sys
from threading import local

from build_portal_suite_site import (
    date_folder_to_iso, institution_hub_for_item, item_display_title, item_industry,
    item_institution, item_published_date, recent_index_copies, topic_hub_for_label,
)
from portal_discovery_quality import research_entities
from portal_recent_guides import (
    LENSES, REPORT_ID, TOPICS, PublicSite, Storage, clean, editions, good_title, iso,
    public_path, timestamp,
)
from portal_reading_pairs import specific_topics
from portal_report_visibility import FLOOR_PATH, retired_report_ids, retirement_floor

OUTPUT = "_discovery/latest-reports/v1.json"
BJT = timezone(timedelta(hours=8))
HEARTBEAT = timedelta(hours=12)
DAYS = 14
LIMIT = 30
MAIN_CHECKS = 36
RELATED_CHECKS = 24
SUFFIX = re.compile(r"[-_~\s–—]+(20\d{2}-\d{2}-\d{2}|20\d{6}|\d{6})(?:\.pdf)?$", re.I)


def valid_day(raw):
    try:
        return date.fromisoformat(date_folder_to_iso(str(raw))).isoformat()
    except ValueError:
        return ""


def catalog_day(row):
    # first_seen is persistent across rescans. The oldest known folder provides
    # a conservative fallback for older catalog records without that timestamp.
    first = row.get("first_seen_at_bjt")
    if first:
        return valid_day(str(first)[:10])
    folders = [row.get("date_folder"), *(row.get("date_folders") or [])]
    return min((day for raw in folders if (day := valid_day(raw))), default="")


def dates(row, today):
    """Never infer publication from a title, folder, file mtime or PDF repair."""
    catalog = catalog_day(row)
    published = item_published_date(row)
    if not catalog or catalog > today or published > today or (row.get("published_at") and not published):
        return None
    suffix = set()
    for field in ("title", "title_zh"):
        match = SUFFIX.search(str(row.get(field) or "").strip())
        if match:
            suffix.add(valid_day(match[1]))
    # A contradictory translation is not reliable evidence. A separately
    # supplied source date can still stand on its own.
    title_day = next(iter(suffix)) if len(suffix) == 1 else ""
    if title_day > today:
        title_day = ""
    if suffix and not title_day and not published:
        return None  # Do not reclassify a future or invalid title as old reading.
    return catalog, published, title_day


def ready(title):
    if not title or re.search(r"(?:untitled report|placeholder|待更新|示例报告|仅供内部|内部专用)", title, re.I):
        return ""
    return good_title(title)


def candidate(row, when):
    title = ready(item_display_title(row))
    if not title:
        return None
    catalog, published, title_day = when
    institution = clean(item_institution(row))
    bank = institution_hub_for_item(row) or {}
    topic = next((lens.topic for lens in LENSES if lens.matches(title)), "")
    if not topic:
        fields = {k: row.get(k) for k in ("title", "title_zh", "industry", "sector", "category")}
        topic = (topic_hub_for_label(item_industry(fields)) or {}).get("slug", "")
    return {
        "id": row["id"], "title": title,
        "institution": institution if institution != "研究机构" and len(institution) <= 100 else "",
        "topic_slug": topic if topic in TOPICS else "", "institution_slug": bank.get("slug", ""),
        "catalog_date": catalog, "title_date": title_day, "published_date": published,
        "path": public_path(row["id"]), "related": [],
    }


# Related links require a named entity or a narrow shared subject. A generic
# category, institution, AI mention or geographical overlap is insufficient.
PAIRS = (
    (r"人工智能|(?<![a-z])AI(?![a-z])|算力", r"资本支出|资本开支|\bcapex\b|capital expenditure"),
    (r"中国互联网|中国网络平台|china(?:'s)? internet|chinese internet", r"人工智能|(?<![a-z])AI(?![a-z])"),
    (r"中国|china|chinese", r"房地产|楼市|房价|housing market|property market"),
    (r"人民币|CNY|CNH|RMB", r"中间价|定盘|fixing|fix model"),
    (r"美联储|federal reserve|FOMC", r"政策利率|降息|加息|rate (?:cut|hike)"),
)
DISTINCT = (
    r"功率半导体|power semiconductors?", r"先进封装|CoWoS|advanced packaging",
    r"稀土|rare earths?", r"人形机器人|humanoid", r"固态电池|solid.state batter",
    r"光模块|optical transceiver", r"胰高血糖素样肽|GLP[- ]?1\b",
)
TICKER = re.compile(r"(?<![a-z0-9])(?:[a-z]{1,5}\.(?:US|O|N)|\d{4,6}\.(?:HK|TWO|TW|T|KS|SH|SZ))(?![a-z0-9])", re.I)


def signals(row):
    text = " ".join(str(row.get(k) or "") for k in ("title", "title_zh"))
    companies, topics = research_entities(text)
    keys = {f"company:{key}" for key in companies}
    keys.update(specific_topics(text + " " + row.get("_verified_subject", "")))
    keys.update("ticker:" + k.casefold() for k in TICKER.findall(text))
    keys.update("fine:" + k for k in topics - {"memory", "inflation", "freight"})
    keys.update(f"pair:{i}" for i, (a, b) in enumerate(PAIRS) if re.search(a, text, re.I) and re.search(b, text, re.I))
    keys.update(f"term:{i}" for i, term in enumerate(DISTINCT) if re.search(term, text, re.I))
    return keys


def archives_for(items, public, older, prior=frozenset(), secondary=False, index=None):
    """Rank at most one earlier, different edition for each selected report."""
    wanted = {item["id"]: signals(public[item["id"]]) for item in items}
    all_keys = set().union(*wanted.values())
    if not all_keys:
        return {}
    blocked = set().union(*(editions(public[item["id"]]) for item in items))
    best = {}
    if index is None:
        index = {}
    for row, catalog, day in older:
        if row["id"] not in index:
            index[row["id"]] = signals(row) & all_keys
        shared = index[row["id"]]
        if not shared or editions(row) & blocked:
            continue
        title = ready(item_display_title(row))
        if not title:
            continue
        for rid, requested in wanted.items():
            match = shared & requested
            if not match:
                continue
            score = sum(2 if key.startswith(("company:", "ticker:", "pair:", "specific:")) else 1 for key in match)
            # Only break an equal-relevance tie. No acquisition metric, channel
            # or membership label is part of the public record.
            exact = any(k.startswith(("ticker:", "company:", "specific:", "pair:")) for k in match)
            if secondary and not exact:
                continue
            preferred = secondary and row["id"] in prior
            priority = (score, preferred, day, catalog, row["id"])
            if rid not in best or priority > best[rid][0]:
                best[rid] = (priority, row["id"], {"path": public_path(row["id"]), "title": title, "catalog_date": catalog})
    return best


def generate(catalog, today, floor, live, prior=frozenset()):
    last_day = today.isoformat()
    cutoff = (today - timedelta(days=DAYS - 1)).isoformat()
    retired = retired_report_ids(catalog) | floor
    public, fresh, older = {}, [], []
    for row in catalog["items"]:
        rid = row.get("id")
        if (not isinstance(rid, str) or not REPORT_ID.fullmatch(rid) or rid in retired
                or not (row.get("title") or row.get("title_zh"))):
            continue
        if rid in public:
            raise ValueError("Duplicate catalog ID")
        public[rid] = row
        when = dates(row, last_day)
        if not when:
            continue
        added, published, title_day = when
        rank_day = published or title_day
        if rank_day >= cutoff and added >= cutoff:
            fresh.append((rank_day, bool(published), added, rid, when))
        elif added < cutoff and rank_day < cutoff:
            older.append((row, added, rank_day or added))

    # Never make the old catalog chronological by its file modification dates.
    pool, names = [], set()
    for day, _, _, rid, when in sorted(fresh, reverse=True):
        # A recurring research series may reuse the same text every week.
        keys = {(day, name) for name in editions(public[rid])}
        if not keys or keys & names:
            continue
        entry = candidate(public[rid], when)
        if entry:
            pool.append(entry)
            names.update(keys)
        if len(pool) == MAIN_CHECKS:
            break
    with ThreadPoolExecutor(max_workers=4) as workers:
        main = []
        for offset in (0, LIMIT):
            batch = pool[offset:offset + LIMIT]
            main.extend(row for row, ok in zip(batch, workers.map(live, (row["id"] for row in batch))) if ok)
            # Keep a text index if the original fails its live public check.
            copies = recent_index_copies([public[row["id"]] for row in main], last_day)
            main = [row for row in main if row["id"] not in copies]
            if len(main) >= LIMIT:
                break
        main = main[:LIMIT]
        index = {}
        related = archives_for(main, public, older, index=index)
        # No primary cards or previously selected references are displaced.
        used = {value[1] for value in related.values()}
        # Secondary links can also come from ordinary earlier studies. A link
        # therefore never discloses whether that work appeared in an aggregate.
        alternatives = (entry for entry in older if entry[0]["id"] not in used)
        extra = archives_for(main, public, alternatives, prior, secondary=True, index=index) if related else {}
        # One earlier link belongs to the strongest match on the page.
        owners = {}
        for rid in sorted(related, key=lambda key: related[key][0], reverse=True):
            owners.setdefault(related[rid][1], rid)
        checks = list(owners)[:RELATED_CHECKS]
        verified = {owners[old] for old, ok in zip(checks, workers.map(live, checks)) if ok}
        for entry in main:
            if entry["id"] in verified:
                entry["related"] = [related[entry["id"]][2]]
        # Only add equally relevant, different-edition comparisons. The total
        # request ceiling and the existing order of primary links still apply.
        additions = {}
        for rid in sorted(extra, key=lambda k: extra[k][0], reverse=True):
            (score, *_), old, link = extra[rid]
            if rid in verified and score >= related[rid][0][0]:
                if not editions(public[old]) & editions(public[related[rid][1]]):
                    additions.setdefault(old, (rid, link))
        ids = list(additions)[:max(0, RELATED_CHECKS - len(checks))]
        by_id = {row["id"]:row for row in main}

        def optional_live(rid):
            try:
                return live(rid)
            except Exception:
                return False

        for old, ok in zip(ids, workers.map(optional_live, ids)):
            if ok:
                rid, link = additions[old]
                by_id[rid]["related"].append(link)
    return main


class LatestSite(PublicSite):
    def __init__(self, origin):
        super().__init__(origin)
        self.thread = local()

    def revision(self):
        response = self.site.head(self.origin + "/data/catalog.json", timeout=(5, 15), allow_redirects=False)
        if response.status_code == 405:
            return ""
        if response.status_code != 200:
            raise ValueError("Catalog metadata unavailable")
        revision = response.headers.get("ETag", "")
        if revision:
            try:
                blog = self.site.head(self.origin + "/blog/", timeout=(3, 5), allow_redirects=False)
                if blog.status_code == 200:
                    revision += "|" + blog.headers.get("ETag", "")
            except Exception:
                pass  # The discovery list must stay available independently of the blog.
        return revision

    def live(self, rid):
        # Requests sessions are local to each worker, never shared across threads.
        if not hasattr(self.thread, "site"):
            self.thread.site = PublicSite(self.origin)
        valid = self.thread.site.live(rid)
        if valid and public_path(rid) in self.thread.site.originals:
            self.originals[public_path(rid)] = self.thread.site.originals[public_path(rid)]
        if valid and rid in self.thread.site.reading_pages:
            self.reading_pages[rid] = self.thread.site.reading_pages[rid]
        return valid


# Some titles omit the series name. An editor can resolve these only for an
# exact public ID AND original title. A different edition never inherits a tag.
SUBJECTS = {
    "china_equity_drawdown": "中国股市调整",
    "asia_industrial_capex": "亚洲工业资本开支",
}


def edition_subjects(storage):
    try:
        data = storage.read("_discovery/editorial-subjects/v1.json")
        if not isinstance(data, dict) or data.get("version") != 1:
            return {}
        return {key: (row["original"], SUBJECTS[row["subject"]]) for key, row in data["items"].items()
                if REPORT_ID.fullmatch(key) and isinstance(row.get("original"), str)
                and 0 < len(row["original"]) <= 360 and row.get("subject") in SUBJECTS}
    except Exception:
        return {}


def apply_subjects(catalog, subjects):
    mapped = {}
    for row in catalog["items"]:
        row.pop("_verified_subject", None)
        rid = row.get("id")
        if rid in subjects and row.get("title") == subjects[rid][0]:
            mapped[public_path(rid)] = row["_verified_subject"] = subjects[rid][1]
    return mapped


def earlier_entries(storage, today):
    # Read only the private, de-identified aggregate for a completed day.
    # Missing or malformed evidence must never block the normal new-release list.
    try:
        for offset in (1, 2):
            day = (today - timedelta(days=offset)).isoformat()
            data = storage.read("_analytics/formal-members/v1/" + day + ".json")
            if data is None:
                continue
            if (not isinstance(data, dict) or data.get("schema") != "portal-formal-members-v1"
                    or data.get("through") != day or data.get("privacy") != dict(
                        raw_events=False, private_paths=False, account_identifiers=False)):
                return set()
            return {r["id"] for r in data["report_entries_63d"]["items"] if REPORT_ID.fullmatch(r["id"])
                    and r["n"] > 0 and r["view"].get("confirmed") == r["n"]
                    and r["since_catalog"].get("0-14") == r["n"]}
    except Exception:
        pass
    return set()


class LatestStore(Storage):
    def previous(self):
        value, etag = self.document(OUTPUT)
        if not value:
            return {}, etag, ""
        head = self.head(OUTPUT)
        if not head or head["ETag"] != etag:
            raise RuntimeError("Concurrent refresh")
        return value, etag, head.get("Metadata", {}).get("revision", "")

    def save(self, value, etag, revision):
        condition = {"IfMatch": etag} if etag else {"IfNoneMatch": "*"}
        self.client.put_object(
            Bucket=self.bucket, Key=OUTPUT,
            Body=json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode(),
            Metadata={"revision": revision}, ContentType="application/json; charset=utf-8",
            CacheControl="private, no-store", **condition,
        )
        if self.read(OUTPUT) != value:
            raise ValueError("Snapshot verification failed")


def summary(rows, changed, reused):
    return {
        "active_count": len(rows), "reading_count": sum("reading" in row for row in rows),
        "comparison_count": sum("comparison" in row for row in rows), "related_count": sum(len(row["related"]) for row in rows),
        "changed": str(changed).lower(), "reused": str(reused).lower(),
    }


def refresh(storage, site, now, check_only=False):
    previous, etag, cached_revision = storage.previous()
    generated = timestamp(previous.get("generated_at"))
    current = (previous.get("version") == 1 and isinstance(previous.get("items"), list)
               and generated is not None and now - HEARTBEAT < generated <= now)
    floor = retirement_floor(FLOOR_PATH)
    source = site.revision()
    today = now.astimezone(BJT).date()
    prior = earlier_entries(storage, today)
    subjects = edition_subjects(storage)
    # Recheck immediately after a catalog, date, visibility floor or code change.
    # Keep this fingerprint in private object metadata, outside the public rows.
    digest = sha256(Path(__file__).read_bytes())
    for name in ("portal_recent_guides.py", "portal_public_readings.py", "portal_reading_pairs.py"):
        digest.update(Path(__file__).with_name(name).read_bytes())
    digest.update(json.dumps([source, today.isoformat(), sorted(floor), sorted(prior), sorted(subjects.items())]).encode())
    revision = digest.hexdigest()
    if current and source and revision == cached_revision:
        return summary(previous["items"], changed=False, reused=True)

    catalog = site.catalog()
    verified = apply_subjects(catalog, subjects)
    rows = generate(catalog, today, floor, site.live, prior)
    site.add_readings(rows, verified)
    if source and source.split("|", 1)[0] != site.revision().split("|", 1)[0]:
        raise RuntimeError("Catalog changed during refresh")
    changed = previous.get("version") != 1 or rows != previous.get("items")
    if not check_only:
        if changed or not current:
            storage.save({"version": 1, "generated_at": iso(now), "items": rows}, etag, revision)
        elif source and revision != cached_revision:
            # Only refresh the ETag fingerprint. No invented publication update.
            storage.save(previous, etag, revision)
    return summary(rows, changed, reused=False)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Read only. Print aggregate totals.")
    args = parser.parse_args()
    try:
        status = refresh(LatestStore(), LatestSite(os.environ["PORTAL_SITE_URL"]), datetime.now(timezone.utc), args.check)
        print(json.dumps(status))
        if os.getenv("GITHUB_OUTPUT"):
            with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as output:
                for key, value in status.items():
                    print(f"{key}={value}", file=output)
    except Exception as exc:
        # Do not log HTTP URLs, storage paths, secrets or titles.
        trace = exc.__traceback__
        lines = []
        while trace:
            if trace.tb_frame.f_code.co_filename == __file__:
                lines.append(str(trace.tb_lineno))
            trace = trace.tb_next
        print(f"Latest reports refresh failed ({type(exc).__name__}, {'/'.join(lines)}).", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
