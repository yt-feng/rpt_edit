import io
import unittest
from unittest.mock import Mock, patch

import sync_disposable_domains as sync


CC0_ONLY = {"10minutemail.com", "mail.tm"}


def feed(*extra):
    return "\n".join(sorted(sync.REQUIRED.union(extra))).encode("ascii")


class SnapshotTests(unittest.TestCase):
    def build(self, first, second=feed(*CC0_ONLY)):
        feeds = {name: (url, len(required), required) for name, (url, _, required) in sync.FEEDS.items()}
        with (patch.object(sync, "FEEDS", feeds), patch.object(sync, "MIN_DOMAINS", len(sync.REQUIRED)),
              patch.object(sync, "download", side_effect=[first, second])):
            return sync.build_snapshot()

    def test_clean_union_keeps_only_individual_domains(self):
        source = b"# Fake and Temp Mail Providers\n\n## example.com\n" + feed("co.uk", "ddns.net", "github.io", "demo.ddns.net", "extra.org",
                      "blackpoolsixth.ac.uk", "univ.edu", "mail.univ.edu.cn", "ttc.edu.hk",
                      "dallas.gov", "local.gov.cn", "agent.qq.com")
        self.assertEqual(self.build(source, feed("extra.org", "cc0-only.net", *CC0_ONLY)),
                         feed("demo.ddns.net", "extra.org", "cc0-only.net", *CC0_ONLY) + b"\n")

    def test_protected_mail_and_subdomains_reject_update(self):
        for domain in ["qq.com", "gmail.com", "163.com", "vip.126.com", "263.com", "outlook.com", "privaterelay.appleid.com"]:
            with self.subTest(domain=domain), self.assertRaisesRegex(ValueError, "protected"):
                self.build(feed(), feed(domain, *CC0_ONLY))

    def test_missing_domain_malformed_or_too_small(self):
        for data in [feed("extra.com").replace(b"yopmail.com", b"other.com"),
                     feed("*.example.com"), feed("a..example.com"), feed("a@b.com"),
                     feed("a" * 64 + ".net"), feed() + b"\n\xff"]:
            with self.subTest(data=data), self.assertRaises(ValueError):
                self.build(data)
        with self.assertRaisesRegex(ValueError, "incomplete"):
            self.build(feed(), feed("10minutemail.com", "cc0-only.net"))
        with patch.object(sync, "download", return_value=feed()), self.assertRaisesRegex(ValueError, "incomplete"):
            sync.build_snapshot()

    def test_oversize_result_and_failed_upstream_never_publish(self):
        with patch.object(sync, "MAX_BYTES", 32), self.assertRaisesRegex(ValueError, "size"):
            self.build(feed())
        with patch("sys.argv", ["sync", "--upload-r2"]), patch.object(sync, "publish") as upload, \
                patch.object(sync, "download", side_effect=TimeoutError), self.assertRaises(TimeoutError):
            sync.main()
        upload.assert_not_called()

    def test_check_only_default(self):
        with patch("sys.argv", ["sync"]), patch.object(sync, "build_snapshot", return_value=b"a.com\n"), \
                patch.object(sync, "publish") as upload, patch("builtins.print") as output:
            sync.main()
        upload.assert_not_called()
        self.assertIn('"domains": 1', output.call_args.args[0])


def response(data):
    return {"Body": io.BytesIO(data), "ContentLength": len(data)}


class PublicationTests(unittest.TestCase):
    def setUp(self):
        self.client = Mock()
        self.client.exceptions.NoSuchKey = FileNotFoundError
        self.body = b"a.com\nb.net\n"

    def test_first_publish_reads_back_exact_object(self):
        self.client.get_object.side_effect = [FileNotFoundError, response(self.body)]
        self.assertEqual(sync.publish(self.client, "bucket", self.body), "verified")
        kwargs = self.client.put_object.call_args.kwargs
        self.assertEqual(kwargs["Body"], self.body)
        self.assertEqual(kwargs["Key"], "_account/disposable-domains/v1/domains.txt")
        self.assertEqual(self.client.get_object.call_count, 2)

    def test_unchanged_or_large_drop_preserves_old_object(self):
        self.client.get_object.side_effect = [response(self.body), response(self.body)]
        self.assertEqual(sync.publish(self.client, "bucket", self.body), "unchanged")
        with self.assertRaisesRegex(ValueError, "drop"):
            sync.publish(self.client, "bucket", b"a.com\n")
        self.client.put_object.assert_not_called()

    def test_readback_failure_restores_last_good_object(self):
        old = b"old.com\n"
        self.client.get_object.side_effect = [response(old), response(b"bad.net\n")]
        with self.assertRaisesRegex(ValueError, "readback"):
            sync.publish(self.client, "bucket", self.body)
        self.assertEqual([call.kwargs["Body"] for call in self.client.put_object.call_args_list], [self.body, old])

    def test_storage_error_is_not_a_missing_object(self):
        self.client.get_object.side_effect = PermissionError
        with self.assertRaises(PermissionError):
            sync.publish(self.client, "bucket", self.body)
        self.client.put_object.assert_not_called()


if __name__ == "__main__":
    unittest.main()
