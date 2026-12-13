"""Offline Cloudflare and public RSS tests. No real HTTP requests."""
from email.message import Message
from io import BytesIO
import json
import os
import unittest
from unittest.mock import patch
from urllib.error import HTTPError

if __package__:
    from . import macronotes_route as route
else:
    import macronotes_route as route

ACCOUNT = "a" * 32
ZONE = "b" * 32
ZONE_PATH = f"/zones?name=kcdesk.com&account.id={ACCOUNT}"
ROUTES = f"/zones/{ZONE}/workers/routes"
TENANT = f"/accounts/{ACCOUNT}/workers/subdomain"
ZONES = [{"id": ZONE, "name": "kcdesk.com", "account": {"id": ACCOUNT}}]
DEFAULT = {"pattern": "kcdesk.com/*", "script": "site"}
PODCAST = {"pattern": "kcdesk.com/macronotes/*", "script": "macronotes-feed"}
URL = "https://kcdesk.com/macronotes/feed.xml"
ALT = "https://macronotes-feed.example-1.workers.dev/macronotes/feed.xml"


class Reply(BytesIO):
    status = 200

    def __init__(self, body, mime="application/json"):
        super().__init__(body.encode())
        self.headers = Message()
        self.headers["Content-Type"] = mime


def api(result):
    return Reply(json.dumps({"success": True, "result": result}))


def feed(url=URL):
    return Reply(f'<rss version="2.0" xmlns:atom="http://www.w3.org/2005/Atom"><channel>'
                 f'<title>MacroNotes</title><atom:link rel="self" href="{url}"/></channel></rss>',
                 "application/rss+xml; charset=utf-8")


def denied():
    return HTTPError("private", 403, "private", {}, None)


@patch.dict(os.environ, R2_ACCOUNT_ID=ACCOUNT, CLOUDFLARE_API_TOKEN="test-only")
class RouteTest(unittest.TestCase):
    def setUp(self):
        opener = patch.object(route, "build_opener")
        delay = patch.object(route.time, "sleep")
        self.http = opener.start().return_value.open
        delay.start()
        self.addCleanup(opener.stop)
        self.addCleanup(delay.stop)

    @property
    def requests(self):
        return [call.args[0] for call in self.http.call_args_list]

    @property
    def writes(self):
        return [req for req in self.requests if req.get_method() != "GET"]

    def test_create_readback_and_feed_without_authorization(self):
        self.http.side_effect = [api(ZONES), api([DEFAULT]), api(PODCAST), api([DEFAULT, PODCAST]), feed()]
        self.assertEqual(route.publish(), URL)
        self.assertEqual([r.full_url for r in self.requests],
                         [route.API + p for p in [ZONE_PATH, ROUTES, ROUTES, ROUTES]] + [URL])
        self.assertEqual(len(self.writes), 1)
        self.assertEqual(self.writes[0].get_method(), "POST")
        self.assertEqual(json.loads(self.writes[0].data), PODCAST)
        self.assertFalse(self.requests[-1].has_header("Authorization"))

    def test_existing_route_and_delayed_public_feed(self):
        self.http.side_effect = [api(ZONES), api([PODCAST]), Reply("html", "text/html"), feed(ALT), feed()]
        self.assertEqual(route.publish(), URL)
        self.assertEqual(self.writes, [])

    def test_conflict_or_incomplete_inventory_never_writes(self):
        for pattern in [route.PATTERN, "https://kcdesk.com/macronotes/*",
                        "kcdesk.com/macronotes/episodes/*", "*kcdesk.com/macronotes/feed.xml"]:
            self.http.side_effect = [api(ZONES), api([{"pattern": pattern}])]
            with self.assertRaises(route.RouteError):
                route.publish()
        partial = Reply('{"success":true,"result":[],"result_info":{"total_count":2}}')
        self.http.side_effect = [api(ZONES), partial]
        with self.assertRaises(route.RouteError):
            route.publish()
        self.assertEqual(self.writes, [])

    def test_ambiguous_success_does_not_replay(self):
        self.http.side_effect = [api(ZONES), api([]), TimeoutError(), api([]), api([PODCAST]), feed()]
        self.assertEqual(route.publish(), URL)
        self.assertEqual(len(self.writes), 1)

    def test_replay_only_after_rechecking_absence(self):
        self.http.side_effect = [api(ZONES), api([]), TimeoutError(), api([]), api([]),
                                 api(PODCAST), api([PODCAST]), feed()]
        self.assertEqual(route.publish(), URL)
        self.assertEqual([r.get_method() for r in self.requests],
                         ["GET", "GET", "POST", "GET", "GET", "POST", "GET", "GET"])

    def test_acknowledged_but_not_visible_does_not_replay(self):
        self.http.side_effect = [api(ZONES), api([]), api(PODCAST), api([]), api([])]
        with self.assertRaises(route.RouteError):
            route.publish()
        self.assertEqual(len(self.writes), 1)

    def test_confirm_manually_connected_route_with_identified_feed_reader(self):
        self.http.side_effect = [denied(), feed()]
        self.assertEqual(route.publish(), URL)
        request = self.requests[-1]
        self.assertEqual(request.get_header("User-agent"), "MacroNotesRSS/1.0")
        self.assertFalse(request.has_header("Authorization"))
        self.assertEqual(self.writes, [])

    def test_fallback_for_unreadable_zone_or_route(self):
        for prefix in ([denied()], [api([])], [api(ZONES), denied()],
                       [api(ZONES), api([]), denied(), api([])]):
            self.http.side_effect = [*prefix, *[denied() for _ in range(6)], api({"subdomain": "example-1"}), feed(ALT)]
            self.assertEqual(route.publish(), ALT)
            self.assertEqual(self.requests[-2].full_url, route.API + TENANT)
            self.assertEqual(self.requests[-1].full_url, ALT)
            self.assertFalse(self.requests[-1].has_header("Authorization"))

    def test_no_unverified_link_or_untrusted_subdomain(self):
        self.http.side_effect = [denied(), *[denied() for _ in range(6)], api({"subdomain": "x.example.org"})]
        with self.assertRaises(route.RouteError):
            route.publish()
        self.http.side_effect = [api(ZONES), api([PODCAST]), *[feed(ALT) for _ in range(6)]]
        with self.assertRaises(route.RouteError):
            route.publish()
        self.assertEqual(self.writes, [])

    def test_no_write_on_network_failure_or_inconsistent_account(self):
        self.http.side_effect = [TimeoutError()] * 3
        with self.assertRaises(route.RouteError):
            route.publish()
        self.http.side_effect = [api([dict(ZONES[0], account={"id": "c" * 32})])]
        with self.assertRaises(route.RouteError):
            route.publish()
        self.assertEqual(self.writes, [])


if __name__ == "__main__":
    unittest.main()
