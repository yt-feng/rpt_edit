"""A catalog refresh must not retain the retired download offer or previous Terms."""
from pathlib import Path
import tempfile
import unittest

import portal_checkin_publication as publication
from build_portal_locales import locale_page_kind


class CoreLocalePolicy(unittest.TestCase):
    def setUp(self):
        self.expected = b'<main data-policy-revision="2026-12-09">'
        self.files = {locale+"/"+name: body for locale in publication.LOCALES
                      for name, body in [("terms.html", self.expected), ("assets/app.js", b'fetch(base+"/rewards")')]}

    def outdated(self):
        return publication.outdated(self.files.get, self.expected, (locale+"/" for locale in publication.LOCALES))

    def test_clean_locales_can_be_retained(self):
        self.assertFalse(self.outdated())
        self.assertEqual(locale_page_kind("https://site.invalid/terms.html", "https://site.invalid"), "core")

    def test_any_legacy_claim_or_terms_selects_rebuild(self):
        for marker in publication.RETIRED_UI:
            with self.subTest(marker=marker):
                self.files["ja/assets/app.js"] = marker
                self.assertTrue(self.outdated())
        self.files["ja/assets/app.js"] = b'ok'
        self.files["ar/terms.html"] = b'<main data-policy-revision="2026-09-12">'
        self.assertTrue(self.outdated())
        self.files["ar/terms.html"] = self.expected
        self.files.pop("ko/terms.html")
        self.assertTrue(self.outdated())

    def test_candidate_checks_the_actual_files_and_present_locale_manifest(self):
        with tempfile.TemporaryDirectory() as d:
            root = Path(d)
            for path, val in {"assets/app.js": b'/rewards', "terms.html": self.expected, **self.files}.items():
                target = root/path
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(val)
            publication.verify_candidate(root,self.expected)
            mf = root/"data/i18n/manifest.json"
            mf.parent.mkdir(parents=True)
            mf.write_text("{}")
            publication.verify_candidate(root,self.expected)
            (root/"ko/assets/app.js").write_text('fetch(api + "/rewards/claim")')
            with self.assertRaisesRegex(ValueError,"outdated Terms"):
                publication.verify_candidate(root,self.expected)

    def test_cross_release_decision_reads_verified_published_bytes(self):
        from unittest.mock import patch
        files={key: {"size":len(val)} for key,val in self.files.items()}
        with patch('verify_prepared_static_slot.read_verified_candidate_body',
                   side_effect=lambda c,b,k,desc,maximum: self.files[k.removeprefix("slot/")]) as read:
            self.assertFalse(publication.active_locales_need_rebuild(None,"bucket","slot/",files,self.expected))
            self.assertEqual(read.call_count,6)


if __name__ == "__main__":
    unittest.main()
