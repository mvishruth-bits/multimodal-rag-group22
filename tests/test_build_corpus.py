"""scripts/build_corpus.py: catalog parsing, layout, validation and HTML-to-Markdown. Offline, no network."""
import csv
import importlib.util
import sys
import tempfile
import unittest
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("build_corpus", ROOT / "scripts" / "build_corpus.py")
bc = importlib.util.module_from_spec(_spec)
sys.modules["build_corpus"] = bc  # dataclasses look the module up while the class is created
_spec.loader.exec_module(bc)


class TestCatalog(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.docs = bc.parse_catalog(bc.CATALOG.read_text(encoding="utf-8"))

    def test_real_catalog_has_100_unique_documents_with_the_summary_counts(self):
        self.assertEqual(len(self.docs), 100)
        self.assertEqual(len({d.doc_id for d in self.docs}), 100)
        self.assertEqual(Counter(d.category for d in self.docs), {"annual-reports": 30, "investor-presentations": 25,
                                                                  "rbi-policy-documents": 25, "financial-literacy": 20})
        self.assertEqual(Counter(d.type for d in self.docs), {"Direct PDF": 74, "Official Page": 26})

    def test_layout_is_category_bank_year_id(self):
        d = next(x for x in self.docs if x.doc_id == "AR-01")
        self.assertEqual(d.path(Path("corpus")).as_posix(),
                         "corpus/annual-reports/state-bank-of-india-sbi/fy2025-26/AR-01.pdf")
        page = next(x for x in self.docs if x.type == "Official Page")
        self.assertEqual(page.path(Path("c")).suffix, ".html")

    def test_later_sections_do_not_override_section_1(self):
        text = ("## 1. Catalog\n| `AR-01` | Bank A | FY2025-26 | T | Direct PDF | https://a/x.pdf |\n"
                "## 2. By bank\n| `AR-01` | Annual Reports | FY2025-26 | T | Direct PDF | https://b/y.pdf |\n"
                "| `AR-02` | Annual Reports | FY2024-25 | T | Direct PDF | https://b/z.pdf |\n")
        docs = bc.parse_catalog(text)
        self.assertEqual([(d.doc_id, d.url, d.institution) for d in docs], [("AR-01", "https://a/x.pdf", "Bank A")])

    def test_malformed_row_raises(self):
        with self.assertRaises(ValueError):
            bc.parse_catalog("## 1. C\n| `AR-01` | Bank | FY | T | Weird | https://a |\n")

    def test_slugify(self):
        self.assertEqual(bc.slugify("Financial Literacy Booklets & Guides"), "financial-literacy-booklets-and-guides")
        self.assertEqual(bc.slugify("Ongoing"), "ongoing")


class TestValidation(unittest.TestCase):
    def test_pdf_magic(self):
        self.assertTrue(bc.looks_like_pdf(b"%PDF-1.7\n..."))
        self.assertFalse(bc.looks_like_pdf(b"<!doctype html><title>Request Rejected</title>"))

    def test_block_page_is_rejected_and_real_page_accepted(self):
        self.assertIn("blocked", bc.page_problem("<html><body>Please verify you are human. CAPTCHA</body></html>"))
        self.assertIn("almost no text", bc.page_problem("<html><body><p>hi</p></body></html>"))
        real = "<html><body>" + "<p>Banks shall maintain records of KYC for five years.</p>" * 20 + "</body></html>"
        self.assertIsNone(bc.page_problem(real))

    def test_html_to_markdown_keeps_headings_tables_and_pdf_links_and_drops_scripts(self):
        page = ("<html><head><title>x</title><script>var a=1;</script></head><body><nav>menu</nav>"
                "<h2>Master Direction</h2><p>Para one.</p><ul><li>item</li></ul>"
                "<table><tr><th>Limit</th><th>Days</th></tr><tr><td>Zero</td><td>3</td></tr></table>"
                "<a href='/docs/MD.PDF'>Download PDF</a></body></html>")
        md = bc.html_to_markdown(page)
        self.assertIn("## Master Direction", md)
        self.assertIn("- item", md)
        self.assertIn("| Limit | Days |", md)
        self.assertIn("| Zero | 3 |", md)
        self.assertIn("[Download PDF](/docs/MD.PDF)", md)
        self.assertNotIn("var a", md)
        self.assertNotIn("menu", md)

    def test_aspnet_page_wrapped_in_a_form_keeps_its_text(self):
        page = "<html><body><form id='aspnetForm'>" + "<p>The Regulated Entity shall verify identity.</p>" * 20 + "</form></body></html>"
        self.assertIsNone(bc.page_problem(page))
        self.assertIn("Regulated Entity", bc.html_to_markdown(page))

    def test_manifest_merges_partial_runs(self):
        docs = bc.parse_catalog(bc.CATALOG.read_text(encoding="utf-8"))
        a, b = docs[0], docs[40]
        with tempfile.TemporaryDirectory() as tmp:
            m = Path(tmp) / "m.csv"
            a.result = {"status": "downloaded", "sha256": "aa"}
            bc.write_manifest([a], m)
            b.result = {"status": "failed", "error": "x"}
            bc.write_manifest([b], m)
            a.result = {"status": "cached", "sha256": "aa"}
            bc.write_manifest([a], m)
            with m.open(encoding="utf-8") as f:
                rows = list(csv.DictReader(f))
        self.assertEqual([(r["doc_id"], r["status"]) for r in rows], [(a.doc_id, "cached"), (b.doc_id, "failed")])


if __name__ == "__main__":
    unittest.main()
