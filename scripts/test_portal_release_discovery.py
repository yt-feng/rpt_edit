import json
import time
import unittest
from types import SimpleNamespace
from unittest.mock import Mock

import portal_release_discovery as delivery
from portal_notify_recent import DELIVERY, LATEST_RECEIPT, LATEST_OUTPUT, LATEST_PAGE, notify

ORIGIN = "https://example.invalid"
KEY = "demo-proof"
BASE = "/blog/20261129-" + "b" * 16 + ".html"
ADDED = BASE.replace("29-", "30-")
VARIANT = "/" + delivery.SCRIPT
REPORTS = "/sitemap-reports-1.xml"
ARTICLES = "/sitemap-blog-1.xml"


def report(n):
    return "/reports/" + format(n, "024x") + ".html"


def response(data, mime="text/html", status=200):
    return SimpleNamespace(status_code=status, headers={"Content-Type": mime}, content=data.encode())


def markup(path):
    rid = path.split("/")[-1].split(".")[0]
    head = '<link rel="canonical" href="' + ORIGIN + path + '">'
    if path.startswith("/reports/"):
        body = ('<body data-report-id="' + rid + '" data-source="catalog" data-page="seo-report">'
                '<a href="../report.html?id=' + rid + '&amp;title=Entry">Read</a>')
    else:
        body = '<body data-page="blog-article" data-source="blog" class="extended-page">'
    return head + body + '<article><h1>Heading</h1></article></body>'


def xml(paths, index=False):
    root, tag = ("sitemapindex", "sitemap") if index else ("urlset", "url")
    elements = "".join(f"<{tag}><loc>{ORIGIN}{path}</loc></{tag}>" for path in paths)
    return f'<{root} xmlns="{delivery.NS[1:-1]}">{elements}</{root}>'


class Storage:
    def __init__(self):
        self.bucket, self.client, self.version, self.objects = "private", self, 0, {}
        self.collection_version = 0

    def document(self, key):
        if key not in self.objects:
            return None, None
        tag = self.collection_version if key == delivery.COLLECTIONS else self.version
        return json.loads(self.objects[key]), str(tag)

    def read(self, key):
        return self.document(key)[0]

    def put_object(self, Key, Body, **kwargs):
        if Key == delivery.COLLECTIONS:
            if self.collection_version:
                if kwargs.get("IfMatch") != str(self.collection_version):
                    raise ValueError("Conflict")
            elif kwargs.get("IfNoneMatch") != "*":
                raise ValueError("Unconditional write")
            self.collection_version += 1
        if Key == DELIVERY:
            if self.version:
                if kwargs.get("IfMatch") != str(self.version):
                    raise ValueError("Conflict")
            elif kwargs.get("IfNoneMatch") != "*":
                raise ValueError("Unconditional write")
            self.version += 1
        self.objects[Key] = Body


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        self.storage = Storage()
        self.site = Mock(origin=ORIGIN)
        self.site.get.side_effect = self.get
        self.post = self.site.site.post
        self.post.return_value.status_code = 202
        self.version, self.now = 1, 100
        self.paths = {REPORTS: [report(1)], ARTICLES: [BASE], delivery.EDITION: [VARIANT + BASE]}
        self.overrides = {}

    def get(self, path):
        if path in self.overrides:
            return self.overrides[path]
        if path == "/.well-known/edge-state":
            return response(json.dumps(dict(schema_version=1, slot="a", release_id=format(self.version, "032x"),
                                            tree_sha256=format(self.version, "064x"))))
        if path == "/sitemap.xml":
            return response(xml(list(self.paths) + ["/other.xml"], True))
        if path in self.paths:
            return response(xml(self.paths[path]))
        if path == "/data/discovery_quality.json":
            return response(json.dumps(dict(schema_version=1, reports=len(self.paths[REPORTS]),
                                            articles=len(self.paths[ARTICLES]))))
        if path == "/" + KEY + ".txt":
            return response(KEY)
        return response(markup(path))

    def run_check(self, **kw):
        return delivery.refresh(self.storage, self.site, KEY, self.now, **kw)

    def add(self, n=1):
        self.assertEqual(self.run_check(), "baseline")
        self.version += 1
        self.paths[REPORTS].extend(report(i + 2) for i in range(n))

    def rows(self):
        return self.storage.read(DELIVERY)["recent"]

    def sent(self):
        return [url[len(ORIGIN):] for call in self.post.call_args_list for url in call.kwargs["json"]["urlList"]]

    def test_seed_no_retroactive_requests_unchanged_cost_and_private_fields(self):
        self.add(0)
        self.version = 1
        self.site.get.reset_mock()
        self.assertEqual(self.run_check(), "unchanged")
        self.site.get.assert_called_once_with("/.well-known/edge-state")
        self.assertEqual(self.storage.version, 1)
        self.post.assert_not_called()
        self.assertNotIn(BASE, str(self.storage.objects))
        self.assertNotIn(KEY, str(self.storage.objects))

    def test_larger_than_list_and_batch_drains_without_another_release(self):
        self.add(97)
        self.paths[ARTICLES].append(ADDED)
        self.paths[delivery.EDITION].append(VARIANT + ADDED)
        self.storage.objects[LATEST_RECEIPT] = json.dumps(dict(status=200, submitted_ids=[format(2, "024x")]))
        self.assertEqual(self.run_check(budget=0), "observed")
        self.assertEqual(len(self.rows()), 99)
        self.run_check()
        self.run_check()
        self.assertEqual(self.run_check(), "unchanged")
        self.assertEqual(self.post.call_count, 2)
        self.assertCountEqual(self.sent(), [ADDED, VARIANT + ADDED] + [report(n) for n in range(3, 99)])
        self.assertEqual(self.rows()[report(2)]["stage"], "covered")
        self.assertEqual(self.rows()[report(3)]["http"], 202)
        self.assertNotIn(KEY, str(self.storage.objects))

    def test_rollbacks_and_reordering_do_not_replay(self):
        self.add()
        self.run_check()
        self.version -= 1
        self.paths[REPORTS].remove(report(2))
        self.run_check()
        self.version += 1
        self.paths[REPORTS].insert(0, report(2))
        self.run_check()
        self.assertEqual(self.sent(), [report(2)])

    def test_malformed_incomplete_and_foreign_inventories_never_seed(self):
        for name, payload in [
            (REPORTS, xml([report(1)]).replace(ORIGIN, ORIGIN + ".invalid")),
            (REPORTS, xml([report(1), report(2)])),
            (REPORTS, xml([report(1), report(1)])),
            (ARTICLES, xml([BASE + "?auth=1"])),
            (ARTICLES, xml([report(1)])),
            (delivery.EDITION, xml([VARIANT + ADDED])),
            ("/sitemap.xml", xml([REPORTS, ARTICLES], True)),
            ("/sitemap.xml", xml([REPORTS, ARTICLES, delivery.EDITION, "/sitemap-reports-3.xml"], True)),
            (REPORTS, "<!DOCTYPE foo>" + xml([report(1)])),
        ]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.overrides = {name: response(payload)}
                self.run_check()
        self.assertEqual(self.storage.version, 0)
        self.post.assert_not_called()

    def test_switch_mid_read_and_conflicting_writes(self):
        self.add()
        def change(path):
            if path == REPORTS:
                self.version += 1
            return self.get(path)
        self.site.get.side_effect = change
        with self.assertRaisesRegex(ValueError, "moved"):
            self.run_check()
        self.assertEqual(self.storage.version, 1)
        def other(path):
            if path == REPORTS:
                self.storage.version += 1
            return self.get(path)
        self.site.get.side_effect = other
        with self.assertRaisesRegex(ValueError, "Conflict"):
            self.run_check()
        self.post.assert_not_called()

    def test_visibility_retries_and_withdrawal(self):
        self.add(3)
        for i in (2, 3, 4):
            self.overrides[report(i)] = response("", status=404)
        self.run_check()
        del self.overrides[report(2)]
        self.assertEqual(self.run_check(), "unchanged")
        self.paths[REPORTS].remove(report(3))
        self.version += 1
        for delay in delivery.RETRY:
            self.now += delay
            self.run_check()
        self.assertEqual(self.sent(), [report(2)])
        self.assertEqual(self.rows()[report(3)]["stage"], "withdrawn")
        self.assertEqual(self.rows()[report(4)]["stage"], "held")

    def test_reject_redirects_soft_errors_and_wrong_detail(self):
        path = report(2)
        page = markup(path)
        for bad in (response(page, status=302), response(page, "text/plain"),
                    response(page.replace("report.html", "login.html")),
                    response(page.replace("title=Entry", "request=access")),
                    response(page.replace("<h1>Heading", "<h1>")),
                    response(page + '<meta name="robots" content="NOINDEX">'),
                    response(page + '<link rel="canonical" href="/other/">'),
                    response(page.replace(ORIGIN, ORIGIN + ".invalid"))):
            self.overrides[path] = bad
            self.assertIsNone(delivery.check(self.site, path))
        self.overrides[path] = response(page)
        self.overrides[path].headers["X-Robots-Tag"] = "none"
        self.assertIsNone(delivery.check(self.site, path))

    def test_article_with_late_source_and_valid_card(self):
        card = '<aside data-issue-binding="1">{}</aside>'
        for expected, value in (("awaiting_source", ""), ("linked", '<a href="' + ORIGIN + report(3) + '">OK</a>'),
                                (None, '<a href="/other">Bad</a>')):
            self.overrides[ADDED] = response(markup(ADDED) + card.format(value))
            self.assertEqual(delivery.check(self.site, ADDED), expected)

    def test_receipt_recovers_from_rejection_but_never_replays_a_timeout(self):
        self.add()
        self.post.return_value.status_code = 429
        with self.assertRaises(ValueError):
            self.run_check()
        self.assertEqual(self.rows()[report(2)]["stage"], "waiting")
        self.assertEqual(self.run_check(), "unchanged")
        self.now += delivery.RETRY[0]
        self.post.side_effect = TimeoutError
        with self.assertRaises(TimeoutError):
            self.run_check()
        self.assertEqual(self.rows()[report(2)]["stage"], "unknown")
        self.now += 36000
        self.assertEqual(self.run_check(), "unchanged")
        self.assertEqual(self.post.call_count, 2)

    def test_late_list_appearance_does_not_resend_a_release(self):
        self.add()
        self.run_check()
        rid = format(2, "024x")
        self.storage.objects[LATEST_OUTPUT] = json.dumps(dict(version=1, items=[dict(id=rid, path=report(2))]))
        page = response('<link rel="canonical" href="' + ORIGIN + LATEST_PAGE + '">'
                        '<body data-latest-count="1" data-latest-reports="v1">'
                        '<main><a data-report="' + rid + '" href="' + report(2) + '">Item</a></main>')
        page.headers["x-latest-reports"] = "v1"
        self.overrides[LATEST_PAGE] = page
        notify(self.storage, self.site, KEY, latest=True)
        self.assertEqual(self.sent(), [report(2), LATEST_PAGE])


class CollectionTests(unittest.TestCase):
    A = "/reports/institutions/alpha/"
    B = "/reports/institutions/beta/"

    def setUp(self):
        self.core = DeliveryTests()
        self.core.setUp()
        d = self.core
        self.storage = d.storage
        self.pages = [self.A, self.B, delivery.LIBRARY, delivery.EDITION_HOME]
        d.paths[delivery.PAGES] = self.pages + [self.A + "page/2/", "/private/", "/?q=beta"]
        d.run_check()
        self.assertEqual(self.refresh(), "baseline")
        self.assertEqual(self.refresh(), "unchanged")
        d.post.assert_not_called()
        d.version += 1
        d.now += 1
        d.paths[REPORTS].extend([report(2), report(3)])
        d.paths[ARTICLES].append(ADDED)
        d.storage.objects[LATEST_RECEIPT] = json.dumps(dict(status=200, submitted_ids=[format(2, "024x")]))
        d.run_check()
        self.assertEqual(set(d.sent()), {report(3), ADDED})
        d.post.reset_mock()
        for path in self.pages:
            self.page(path, report(1))

    def page(self, path, *links):
        template = {delivery.LIBRARY: 'data-page="reading-library" data-source="catalog"',
                    delivery.EDITION_HOME: 'data-page="index" data-extended-portal="full"'}.get(
                        path, 'data-page="institution-research"')
        body = "".join('<a href="' + link + '"><b>Item</b></a>' for link in links)
        markup = ('<link rel="canonical" href="' + ORIGIN + path + '"><body ' + template + '>'
                  '<a href="' + report(3) + '">Navigation</a><main><article><h1>List</h1>' + body +
                  '</article></main></body>')
        self.core.overrides[path] = response(markup)
        return markup

    def refresh(self, budget=10):
        return delivery.refresh_collections(self.storage, self.core.site, KEY, self.core.now, time.monotonic() + budget)

    def ledger(self):
        return self.storage.read(delivery.COLLECTIONS)

    def test_new_verified_links_only_once_per_indexable_first_page(self):
        d = self.core
        original = self.storage.objects[DELIVERY]
        self.page(self.A, report(2), ORIGIN + report(3), report(2))
        self.page(self.B, "https://else.invalid" + report(2), report(2) + "?other=x")
        self.page(delivery.LIBRARY, ADDED)
        self.page(delivery.EDITION_HOME, ".." + report(3))
        self.assertEqual(self.refresh(), "acknowledged")
        self.assertEqual(set(d.sent()), {self.A, delivery.LIBRARY, delivery.EDITION_HOME})
        self.assertEqual(len(d.sent()), 3)
        self.assertEqual(self.ledger()["http"], 202)
        self.assertNotIn(KEY, str(self.ledger()))
        self.assertNotIn(report(2), str(self.ledger()))
        self.assertEqual(original, self.storage.objects[DELIVERY])
        d.now += 800
        d.site.get.reset_mock()
        self.assertEqual(self.refresh(), "unchanged")
        d.site.get.assert_not_called()
        d.version += 1
        d.run_check()
        self.page(self.A, report(3), report(2))
        self.assertEqual(self.refresh(), "observed")
        self.assertEqual(d.post.call_count, 1)

    def test_not_visible_or_not_indexable_never_leaks_into_batch(self):
        d = self.core
        bad = self.page(self.A, report(2))
        d.overrides[self.A] = response(bad.replace('rel="canonical"', 'rel="alternate"'))
        self.page(self.B, report(2))
        d.overrides[self.B].headers["X-Robots-Tag"] = "noindex, follow"
        bad = self.page(delivery.EDITION_HOME, report(3))
        d.overrides[delivery.EDITION_HOME] = response(bad.replace("index", "other"))
        bad = self.page(delivery.LIBRARY, report(2))
        d.overrides[delivery.LIBRARY] = response(bad.replace("<a ", "<a hidden "))
        self.assertEqual(self.refresh(), "deferred")
        d.post.assert_not_called()
        d.now += delivery.RETRY[0]
        self.page(self.A, report(2))
        self.assertEqual(self.refresh(), "deferred")
        self.assertEqual(d.sent(), [self.A])

    def test_deadline_rejection_recovery_and_debounce(self):
        d = self.core
        self.page(self.B, report(3))
        self.assertEqual(self.refresh(0), "deferred")
        d.post.assert_not_called()
        d.now += delivery.RETRY[0]
        d.post.return_value.status_code = 429
        self.assertEqual(self.refresh(), "deferred")
        self.assertEqual(self.ledger()["known"], {})
        self.assertEqual(self.refresh(), "deferred")
        d.now += delivery.RETRY[1]
        d.post.return_value.status_code = 200
        self.assertEqual(self.refresh(), "acknowledged")
        self.assertEqual(d.sent(), [self.B, self.B])
        self.assertEqual(self.ledger()["stage"], "accepted")

    def test_lost_response_and_overlapping_new_release_do_not_replay(self):
        d = self.core
        self.page(self.A, report(3))
        d.post.side_effect = TimeoutError()
        with self.assertRaises(TimeoutError):
            self.refresh()
        self.assertEqual(self.ledger()["stage"], "unknown")
        d.post.side_effect = None
        d.now += 1000
        self.assertEqual(self.refresh(), "observed")
        self.assertEqual(d.sent(), [self.A])
        d.version += 1
        d.paths[REPORTS].append(report(4))
        d.run_check()
        d.post.reset_mock()
        self.page(self.B, report(4))
        self.assertEqual(self.refresh(), "acknowledged")
        self.assertEqual(d.sent(), [self.B])

    def test_release_switch_and_competing_writer_before_dispatch(self):
        d = self.core
        self.page(self.A, report(2))
        def get(path):
            if path == self.B:
                d.version += 1
            return d.get(path)
        d.site.get.side_effect = get
        with self.assertRaisesRegex(ValueError, "Release moved"):
            self.refresh()
        d.site.get.side_effect = d.get
        d.version -= 1
        def conflict(path):
            if path == self.B:
                self.storage.collection_version += 1
            return d.get(path)
        d.site.get.side_effect = conflict
        with self.assertRaisesRegex(ValueError, "Conflict"):
            self.refresh()
        d.post.assert_not_called()

    def test_no_old_or_pending_changes(self):
        d = self.core
        self.page(self.A, report(1), report(3))
        ledger = self.storage.read(DELIVERY)
        ledger["recent"][report(3)]["stage"] = "waiting"
        self.storage.objects[DELIVERY] = json.dumps(ledger)
        self.assertEqual(self.refresh(), "observed")
        self.page(self.B, ADDED)
        d.now += delivery.CHANGE_WINDOW
        self.assertEqual(self.refresh(), "unchanged")
        d.post.assert_not_called()

    def test_install_on_existing_receipts_observes_without_submitting(self):
        d = self.core
        self.storage.objects.pop(delivery.COLLECTIONS)
        self.storage.collection_version = 0
        self.page(self.A, report(2))
        self.page(delivery.LIBRARY, ADDED)
        self.assertEqual(self.refresh(), "baseline")
        d.version += 1
        d.now += 1800
        d.run_check()
        self.assertEqual(self.refresh(), "unchanged")
        d.post.assert_not_called()

    def test_delayed_confirmation_refreshes_only_the_newly_changed_page(self):
        d = self.core
        self.page(self.A, report(2))
        self.page(self.B, report(3))
        original = self.storage.objects[DELIVERY]
        ledger = self.storage.read(DELIVERY)
        ledger["recent"][report(3)]["stage"] = "unknown"
        self.storage.objects[DELIVERY] = json.dumps(ledger)
        self.assertEqual(self.refresh(), "acknowledged")
        self.assertEqual(d.sent(), [self.A])
        self.storage.objects[DELIVERY] = original
        self.assertEqual(self.refresh(), "deferred")
        d.now += 600
        self.assertEqual(self.refresh(), "acknowledged")
        self.assertEqual(d.sent(), [self.A, self.B])


if __name__ == "__main__":
    unittest.main()
