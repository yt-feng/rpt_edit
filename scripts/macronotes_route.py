"""Create only the MacroNotes route and print a publicly verified RSS URL."""
import json
import os
import re
import sys
import time
from http.client import HTTPException
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
import xml.etree.ElementTree as ET

API = "https://api.cloudflare.com/client/v4"
HOST = "kcdesk.com"
PATTERN = HOST + "/macronotes/*"
WORKER = "macronotes-feed"
FEED = "/macronotes/feed.xml"


class RouteError(RuntimeError):
    pass


class Retryable(RouteError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def request_json(path, body=None):
    headers = {"Authorization": "Bearer " + os.environ["CLOUDFLARE_API_TOKEN"],
               "Content-Type": "application/json"}
    data = None if body is None else json.dumps(body).encode()
    request = Request(API + path, headers=headers, data=data)
    try:
        with build_opener(NoRedirect()).open(request, timeout=18) as response:
            result = json.load(response)
    except HTTPError as error:
        error.close()
        if error.code in (401, 403):
            raise PermissionError from None
        if error.code in (408, 429) or error.code >= 500:
            raise Retryable("Cloudflare unavailable") from None
        raise RouteError(f"Cloudflare rejected request (HTTP {error.code})") from None
    except (OSError, HTTPException, ValueError):
        raise Retryable("Cloudflare response unavailable") from None
    if not isinstance(result, dict) or result.get("success") is not True or "result" not in result:
        raise RouteError("Cloudflare did not confirm the request")
    rows = result["result"]
    if isinstance(rows, list) and (result.get("result_info") or {}).get("total_count", len(rows)) != len(rows):
        raise RouteError("Incomplete Cloudflare inventory")
    return rows


def read(path):
    for attempt in range(3):
        try:
            return request_json(path)
        except Retryable:
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def present(path):
    routes = read(path)
    if not isinstance(routes, list):
        raise RouteError("Invalid route inventory")
    found = False
    for row in routes:
        pattern = row["pattern"]
        host, _, route = re.sub(r"^https?://", "", pattern, flags=re.I).partition("/")
        host = host.lower()
        if host != HOST and not (host.startswith("*") and HOST.endswith(host[1:])):
            continue
        if pattern == PATTERN and row.get("script") == WORKER and not found:
            found = True
            continue
        # Keep the site's catch-all. Never shadow a more specific podcast route or exclusion.
        if route.lower().startswith("macronotes/") or (
            route not in ("", "*") and route.endswith("*") and "macronotes/".startswith(route[:-1].lower())
        ):
            raise RouteError("Conflicting podcast route. No existing route was changed.")
    return found


def ensure_route(account):
    zones = read(f"/zones?name={HOST}&account.id={account}")
    if zones == []:  # A token without zone access can see an empty filtered list.
        raise PermissionError
    if (not isinstance(zones, list) or len(zones) != 1 or zones[0]["name"] != HOST
            or zones[0]["account"]["id"] != account or not re.fullmatch("[a-f0-9]{32}", zones[0]["id"])):
        raise RouteError("Ambiguous or mismatched zone")
    path = f"/zones/{zones[0]['id']}/workers/routes"
    if present(path):
        return
    for attempt in range(2):
        error = None
        try:
            request_json(path, {"pattern": PATTERN, "script": WORKER})
        except (PermissionError, RouteError) as exc:
            error = exc
        # A timeout can follow a successful write. Read back before any second POST.
        if present(path):
            return
        if error and not isinstance(error, Retryable):
            raise error
        time.sleep(2 ** (attempt + 1))
        if present(path):
            return
        if error is None:  # Never replay a write already acknowledged by Cloudflare.
            break
    raise RouteError("Route creation not confirmed")


def verify(url):
    request = Request(url, headers={"Accept": "application/rss+xml", "Cache-Control": "no-cache",
                                    "User-Agent": "MacroNotesRSS/1.0"})
    for attempt in range(6):
        try:
            with build_opener(NoRedirect()).open(request, timeout=12) as response:
                if response.status == 200 and response.headers.get_content_type() == "application/rss+xml":
                    root = ET.fromstring(response.read(8 * 1024 * 1024))
                    link = root.find("channel/{http://www.w3.org/2005/Atom}link[@rel='self']")
                    if (root.tag == "rss" and root.get("version") == "2.0"
                            and root.findtext("channel/title") == "MacroNotes"
                            and link is not None and link.get("href") == url):
                        return url
        except HTTPError as error:
            error.close()
        except (OSError, HTTPException, ET.ParseError, ValueError):
            pass
        if attempt < 5:
            time.sleep(min(2 ** attempt, 12))
    raise RouteError("Public MacroNotes RSS verification failed")


def publish():
    account = os.environ.get("R2_ACCOUNT_ID", "")
    if not re.fullmatch("[a-f0-9]{32}", account) or not os.environ.get("CLOUDFLARE_API_TOKEN"):
        raise RouteError("Missing or invalid Cloudflare environment")
    try:
        ensure_route(account)
        origin = "https://" + HOST
    except PermissionError:
        print("Zone route unavailable to this token, checking public podcast endpoints.", file=sys.stderr)
        try:
            return verify("https://" + HOST + FEED)
        except RouteError:
            pass
        subdomain = read(f"/accounts/{account}/workers/subdomain")["subdomain"]
        if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", subdomain):
            raise RouteError("Invalid Workers subdomain")
        origin = f"https://{WORKER}.{subdomain}.workers.dev"
    return verify(origin + FEED)


if __name__ == "__main__":
    try:
        print(publish())
    except RouteError as error:
        sys.exit(str(error))
    except (PermissionError, AttributeError, TypeError, ValueError, KeyError):
        sys.exit("Cloudflare access denied or malformed response")
