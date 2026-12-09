"""Verify that retired publisher content remains unavailable after publication."""
import argparse
import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen
import xml.etree.ElementTree as ET

from portal_report_visibility import member_only_report


def known_ids():
    path = Path(__file__).resolve().parents[1] / "workers/portal-suite-worker/src/retired-report-ids.json"
    return set(json.loads(path.read_text()))


def verify(origin, public, previous, sitemap, lookup, *, historical_ids=()):
    if not public.get("items") or any(member_only_report(row) for row in public["items"]):
        raise ValueError("Public catalog contains restricted records or is empty")
    ids = sorted(set(historical_ids) | set(previous.get("retired_report_ids", [])) | {row["id"] for row in previous["items"] if member_only_report(row)})
    if set(ids).intersection(row.get("id") for row in public["items"]):
        raise ValueError("Retired ID remains in public catalog")
    paths = {f"/reports/{quote(key, safe='')}.html" for key in ids}
    urls = {str(node.text or "").removeprefix(origin) for node in ET.fromstring(sitemap).findall(".//{*}loc")}
    if any(re.search(r"/reports/institutions/jefferies(?:/|$)", url, re.I) for url in urls) or paths & urls:
        raise ValueError("Restricted URLs remain in the public sitemap")
    tests = {"/reports/institutions/jefferies/": (410,), "/ja/reports/institutions/jefferies/": (410,),
             "/api/member/reports": (410,), "/data/i18n/cache-v1.json.gz": (410,)}
    for url in sorted(paths)[:3]:
        tests[url] = tests["/ja"+url] = (404, 410)
    def check(row):
        path, expected = row
        status, headers = lookup(origin + path)
        if status not in expected:
            raise ValueError(f"Unexpected response for a retired page or restricted resource: {status}")
        if status == 410 and "noindex" not in headers.get("X-Robots-Tag", "").lower():
            raise ValueError("Retired resource is missing its noindex header")
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(check, tests.items()))
    return {"previously_public_reports_removed": len(ids), "anonymous_route_checks": len(tests)}


def lookup(url):
    request = Request(url, headers={"Accept": "*/*", "User-Agent": "PortalPublicationCheck/1.0"})
    try:
        response = urlopen(request, timeout=20)
    except HTTPError as error:
        response = error
    with response:
        return response.status, response.headers


if __name__ == '__main__':
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--origin', required=True)
    p.add_argument('--public', type=Path, required=True)
    p.add_argument('--previous', type=Path, required=True)
    p.add_argument('--sitemap', type=Path, required=True)
    a = p.parse_args()
    print(json.dumps(verify(a.origin.rstrip('/'), json.loads(a.public.read_bytes()), json.loads(a.previous.read_bytes()),
                            a.sitemap.read_bytes(), lookup, historical_ids=known_ids())))
