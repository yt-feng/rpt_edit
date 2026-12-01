"""Offline contracts for WIPO Publications and ECB Working Paper RSS."""
import unittest
from xml.etree import ElementTree as ET

from institution_research_rss import parse_research_feed, validate_research_pdf_url, wipo_pdf_candidates


WIPO_LANDING = "https://www.wipo.int/publications/en/details.jsp?id=4886"
WIPO_PDF = "https://www.wipo.int/edocs/pubdocs/en/wipo-pub-941-2026-en-world-intellectual-property-indicators-2026.pdf"
ECB_PDF = "https://www.ecb.europa.eu//pub/pdf/scpwps/ecb.wp3302~7ff8a286bc.en.pdf"


def feed(*entries):
    root = ET.Element("rss")
    channel = ET.SubElement(root, "channel")
    for entry in entries:
        item = ET.SubElement(channel, "item")
        for key, value in entry.items():
            ET.SubElement(item, key).text = value
    return ET.tostring(root)


def wipo(guid="4886", title="World Intellectual Property Indicators 2026", **extra):
    return {"title": title, "link": "https://www.wipo.int/publications/en/details.jsp?id=" + guid,
            "guid": guid, "pubDate": "Tue, 17 Nov 2026", **extra}


def ecb(title="Headwind or tailwind? How banks interpret borrowers’ AI exposure", url=ECB_PDF, **extra):
    return {"title": title, "link": url, "guid": url, "pubDate": "Mon, 19 Oct 2026 11:00:00 +0200",
            "description": "We use estimates for private firms to study the rise of generative AI.", **extra}


class ResearchFeedTests(unittest.TestCase):
    def test_wipo_keeps_off_topic_entries_and_publisher_calendar_day(self):
        rows = parse_research_feed("wipo", feed(
            wipo(), wipo("4889", "Insuring Innovation: A Pocket Guide to IP and Insurance for SMEs"),
            wipo("4888", "IP Insights from SMEs and Startups in Germany",
                 description="A quantitative study examines how innovative SMEs use intellectual property."),
            wipo("4890", "Country Perspectives Mexico’s Journey",
                 description="IP-backed financing is one of several opportunities for innovation in this series."),
            wipo("4874", "Global Innovation Index 2026: Executive Version"),
            wipo("4891", "Artificial intelligence in practice",
                 description="Explore the opportunities at an industry event."),
            wipo("4893", "Innovation adoption", pubDate="Thu, 26 Nov 2026 23:00:00 -0500"),
            wipo("4894", "Unreadable date", pubDate="sometime next month"),
            wipo("4895", "Unrelated GUID", link=WIPO_LANDING),
            wipo("4896", "Third-party link", link="https://www.example.org/?id=4896"),
            wipo("4897", "Duplicate IDs", link=WIPO_LANDING + "&id=4897"),
        ))
        self.assertEqual(rows[0], {"title": "World Intellectual Property Indicators 2026", "link": WIPO_LANDING,
                                   "guid": "4886", "date": "2026-11-17", "research_topic": True})
        self.assertEqual([r["research_topic"] for r in rows], [True, False, True, False, False, False, False])
        self.assertEqual(rows[-1]["date"], "2026-11-26")

    def test_ecb_normalizes_url_revision_keeping_number_and_timestamp(self):
        first = parse_research_feed("ecb", feed(ecb(), ecb(url=ECB_PDF.replace("7ff8a286bc", "123456789a"))))
        self.assertEqual(first, [{"title": "Headwind or tailwind? How banks interpret borrowers’ AI exposure",
                                 "link": ECB_PDF.replace("eu//pub", "eu/pub"), "guid": "ecb-wp-3302",
                                 "date": "2026-10-19T11:00:00+02:00", "research_topic": True}])
        second = parse_research_feed("ecb", feed(ecb(url=ECB_PDF.replace("7ff8a286bc", "123456789a"))))
        self.assertEqual(first[0]["guid"], second[0]["guid"])
        self.assertNotEqual(first[0]["link"], second[0]["link"])

    def test_ecb_requires_targeted_evidence_and_ignores_passing_references(self):
        titles_and_abstracts = [
            ("Deep-π*: a neural network estimate of trend inflation", "We examine how macroeconomic conditions relate to trend inflation."),
            ("Monetary policy, segmented capital markets and innovation", "We identify a mechanism linking capital markets and innovation."),
            ("Industrial upgrading in China", "Survey evidence tracks adoption among Chinese manufacturers."),
            ("Enterprise investment", "We estimate the impact of artificial intelligence on enterprise investment."),
            ("Enterprise investment in Europe", "We analyse a dataset of European firms. China is mentioned for context."),
            ("The geography of financial frictions", "We use proprietary bank survey data to estimate firm financing constraints."),
            ("Supervisory effectiveness in credit risk", "We study the impact of banking supervision. We also use large language models for classification."),
            ("Country economic outlook for China", "Perspectives for the coming decade."),
        ]
        for title, abstract in titles_and_abstracts[:4]:
            with self.subTest(title=title):
                self.assertTrue(parse_research_feed("ecb", feed(ecb(title, description=abstract)))[0]["research_topic"])
        for title, abstract in titles_and_abstracts[4:]:
            with self.subTest(title=title):
                self.assertFalse(parse_research_feed("ecb", feed(ecb(title, description=abstract)))[0]["research_topic"])

    def test_validates_english_publisher_paths_including_final_url(self):
        self.assertTrue(validate_research_pdf_url(ECB_PDF, "ecb"))
        self.assertTrue(validate_research_pdf_url(WIPO_PDF, "wipo"))
        invalid = [
            (ECB_PDF.replace(".en.pdf", ".de.pdf"), "ecb"),
            (ECB_PDF.replace("ecb.wp", "ecb.op"), "ecb"),
            (ECB_PDF.replace("europa.eu", "europa.eu.example.org"), "ecb"),
            (ECB_PDF.replace("www.", "account@www."), "ecb"),
            (ECB_PDF.replace("https:", "http:"), "ecb"),
            (WIPO_PDF + "?next=public", "wipo"),
            (WIPO_PDF.replace("/en/", "/fr/"), "wipo"),
            (WIPO_PDF.replace("/en/", "/en/../fr/"), "wipo"),
            (WIPO_PDF.replace("wipo.int", "wipo.int:9090"), "wipo"),
            (WIPO_PDF.replace("/edocs/pubdocs", "/news"), "wipo"),
            (WIPO_PDF, "ecb"), (ECB_PDF, "wipo"),
        ]
        for url, institution in invalid:
            with self.subTest(url=url):
                self.assertFalse(validate_research_pdf_url(url, institution))
        self.assertEqual(parse_research_feed("ecb", feed(ecb(url=invalid[0][0]))), [])

    def test_wipo_picks_only_english_original_in_current_download_box(self):
        def anchor(url, label):
            return f'<a href="{url}">{label}</a>'
        other = WIPO_PDF.replace("941-2026", "941-2025")
        unrelated = anchor(other, "English")
        html = (unrelated + '<div class="complementary-q" id="download"><div class="box">'
                '<h3>Read online</h3><ul><li>' + unrelated + '</li></ul>'
                '<h3 class="box__header">Download</h3><ul><li>'
                + anchor(WIPO_PDF.replace("https://www.wipo.int", ""), 'English <img alt="PDF"/>')
                + anchor(WIPO_PDF, "English") + anchor(other, "Français")
                + anchor("https://external.example.org/edition.pdf", "English")
                + '</li></ul></div></div><div><h3>Related publications</h3>' + unrelated + '</div>')
        self.assertEqual(wipo_pdf_candidates(html, WIPO_LANDING, WIPO_LANDING), [WIPO_PDF])
        for final in (WIPO_LANDING.replace("4886", "4885"), WIPO_LANDING.replace("wipo.int", "unrelated.org")):
            self.assertEqual(wipo_pdf_candidates(html, final, WIPO_LANDING), [])
        ambiguous = html.replace(anchor(other, "Français"), unrelated)
        self.assertEqual(wipo_pdf_candidates(ambiguous, WIPO_LANDING, WIPO_LANDING), [])
        self.assertEqual(wipo_pdf_candidates(unrelated, WIPO_LANDING, WIPO_LANDING), [])
        self.assertEqual(wipo_pdf_candidates(html.replace(">Download<", ">Related material<"), WIPO_LANDING, WIPO_LANDING), [])


if __name__ == "__main__":
    unittest.main()
