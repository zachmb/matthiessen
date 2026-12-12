"""10-K text-change ("Lazy Prices") tests. Tiny inline HTML fixtures; the clients get a fake
`http`, nothing touches the network."""
import argparse
import json
import random
import tempfile
import unittest
from datetime import date, datetime
from pathlib import Path

from mtc.commands import textchange as cmd
from mtc.edgar import EdgarClient
from mtc.edgar import textchange as tc
from mtc.edgar.client import SUBMISSIONS_URL, archive_url
from mtc.signals import SignalStore

VOCAB = [f"{a}{b}{c}" for a in "bcdfgh" for b in "aeiou" for c in ("n", "st", "rk", "mble", "lden")]


def prose(seed, n=400, vocab=VOCAB):
    r = random.Random(seed)
    w = [r.choice(vocab) for _ in range(n)]
    return " ".join(w[i] + ("." if i % 17 == 16 else "") for i in range(n))


def paras(text, size=60):
    w = text.split()
    return "".join(f"<p style=\"margin:0\">{' '.join(w[i:i + size])}</p>\n" for i in range(0, len(w), size))


def tenk(rf, mda, business="We make things.", toc=True, labels=True):
    """A 10-K shaped page: optional table of contents, Items 1, 1A, 1B, 7, 7A, 8."""
    toc_html = ("<div>TABLE OF CONTENTS</div>"
                "<div>Item 1. Business 3</div><div>Item 1A. Risk Factors 9</div>"
                "<div>Item 1B. Unresolved Staff Comments 20</div>"
                "<div>Item 7. Management&#8217;s Discussion and Analysis of Financial Condition "
                "and Results of Operations 25</div>"
                "<div>Item 7A. Quantitative and Qualitative Disclosures About Market Risk 40</div>"
                "<div>Item 8. Financial Statements and Supplementary Data 41</div>") if toc else ""
    h = (lambda item, title: f"<div><b>Item&#160;{item}.</b> <b>{title}</b></div>") if labels else \
        (lambda item, title: f"<div><b>{title}</b></div>")
    return ("<html><head><title>10-K</title><style>p {x: y}</style></head><body>"
            "<ix:header><ix:hidden>hiddenword hiddenword</ix:hidden></ix:header>"
            + toc_html + h("1", "Business") + paras(business)
            + (h("1A", "Risk Factors") + paras(rf) if rf is not None else "")
            + h("1B", "Unresolved Staff Comments") + "<p>None.</p>"
            + (h("7", "Management&#8217;s Discussion and Analysis of Financial Condition and "
                      "Results of Operations") + paras(mda) if mda is not None else "")
            + h("7A", "Quantitative and Qualitative Disclosures About Market Risk") + "<p>See above.</p>"
            + h("8", "Financial Statements and Supplementary Data")
            + "<table><tr><td>Revenue</td><td>$</td><td>1,234</td><td>1,100</td></tr>"
              "<tr><td>Costsecretlabel</td><td>$</td><td>(900)</td><td>(850)</td></tr>"
              "<tr><td>Net income</td><td>$</td><td>334</td><td>250</td></tr></table>"
            + "</body></html>")


def submissions(rows):
    """rows: (accession, form, filing date, acceptance UTC, primary document)."""
    cols = list(zip(*rows)) if rows else [[]] * 5
    return {"cik": "1", "filings": {"files": [], "recent": {
        "accessionNumber": list(cols[0]), "form": list(cols[1]), "filingDate": list(cols[2]),
        "reportDate": [d[:4] + "-12-31" for d in cols[2]], "acceptanceDateTime": list(cols[3]),
        "items": [""] * len(rows), "primaryDocument": list(cols[4])}}}


class FakeWeb:
    """url -> body; counts requests per url."""

    def __init__(self):
        self.pages, self.calls, self.fail = {}, [], set()

    def __call__(self, url, headers):
        self.calls.append(url)
        if url in self.fail:
            return 500, b"boom"
        if url not in self.pages:
            return 404, b""
        body = self.pages[url]
        return 200, body if isinstance(body, bytes) else body.encode()


def company(web, cik, rows, docs):
    """Register a submissions list and its documents on the fake web."""
    web.pages[SUBMISSIONS_URL.format(cik=cik)] = json.dumps(submissions(rows))
    for (acc, _form, _filed, _acc, name), html in zip(rows, docs):
        if html is not None:
            web.pages[archive_url(cik, acc, name)] = html


def clients(web, tmp):
    lists = EdgarClient(Path(tmp) / "cache", http=web, sleep=lambda s: None, max_rps=1000)
    docs = tc.NoCacheClient(http=web, sleep=lambda s: None, max_rps=1000, retries=0)
    return lists, docs


class HtmlToText(unittest.TestCase):
    def test_blocks_tables_and_hidden_content(self):
        text = tc.html_to_text(
            "<html><head><title>skipme</title><script>var skipjs;</script></head><body>"
            "<ix:header>hiddenfact</ix:header>"
            "<p>First\nparagraph&nbsp;here</p><div>Second <span style='a>b'>block</span></div>"
            "<table><tr><td>Label</td><td>12</td><td>(3.4)</td></tr>"
            "<tr><td>Other label</td><td>5%</td><td>6</td></tr></table>"
            "<table><tr><td>Item 1A.</td><td>Risk Factors</td></tr></table>"
            "<table><tr><td>&#8226;</td><td>a layout table keeps its prose</td></tr></table>"
            "</body></html>")
        lines = text.split("\n")
        self.assertIn("First paragraph here", lines)          # source newline is not a line break
        self.assertIn("Item 1A. Risk Factors", lines)         # cells of a row share a line
        self.assertIn("• a layout table keeps its prose", lines)
        for gone in ("skipme", "skipjs", "hiddenfact", "Label", "Other label"):
            self.assertNotIn(gone, text)

    def test_unclosed_table_and_plain_text(self):
        self.assertIn("kept text", tc.html_to_text("<html><body><table><tr><td>kept text"))
        plain = tc.html_to_text("<DOCUMENT>\nITEM 1A. RISK FACTORS\nline two\n")
        self.assertEqual(plain.split("\n")[0], "ITEM 1A. RISK FACTORS")


class Sections(unittest.TestCase):
    def test_table_of_contents_is_not_the_section(self):
        rf, mda = prose(1), prose(2)
        text = tc.html_to_text(tenk(rf, mda))
        self.assertEqual(text.count("Item 1A. Risk Factors"), 2)          # TOC entry + the heading
        got = tc.extract_sections(text)
        self.assertEqual((got["rf"][1], got["mda"][1]), ("ok", "ok"))
        self.assertEqual(tc.words(got["rf"][0])[4:], tc.words(rf))        # after "item a risk factors"
        self.assertTrue(got["mda"][0].startswith("Item 7. Management"))
        self.assertEqual(tc.words(got["mda"][0])[-5:], tc.words(mda)[-5:])
        self.assertNotIn("Costsecretlabel", text)                         # the numeric table is gone
        self.assertNotIn("hiddenword", text)

    def test_toc_in_a_table_and_running_page_headers(self):
        rf = prose(3, 500)
        half = len(rf) // 2
        html = ("<html><body><table><tr><td>Item 1A.</td><td>Risk Factors</td><td>9</td></tr>"
                "<tr><td>Item 7.</td><td>MD&amp;A</td><td>25</td></tr>"
                "<tr><td>Item 8.</td><td>Financial Statements</td><td>41</td></tr>"
                "<tr><td>Item 9.</td><td>Changes</td><td>90</td></tr></table>"
                f"<p>ITEM 1A &#8212; RISK FACTORS</p><p>{rf[:half]}</p>"
                f"<p>Item 1A. Risk Factors (continued)</p><p>{rf[half:]}</p>"
                "<p>Item 1B. Unresolved Staff Comments</p><p>None</p></body></html>")
        section, status = tc.extract_section(tc.html_to_text(html), "rf")
        self.assertEqual(status, "ok")
        self.assertGreaterEqual(tc.word_count(section), 500)              # both pages of it
        self.assertNotIn("Unresolved", section)

    def test_missing_short_and_title_only(self):
        text = tc.html_to_text(tenk(None, prose(4), toc=False))
        self.assertEqual(tc.extract_section(text, "rf"), ("", "missing"))
        self.assertEqual(tc.extract_section(text, "mda")[1], "ok")
        short = tc.html_to_text(tenk("Not required for smaller reporting companies.", prose(4)))
        self.assertEqual(tc.extract_section(short, "rf")[1], "short")
        untitled = tc.html_to_text(tenk(prose(5), prose(6), toc=False, labels=False))
        rf, status = tc.extract_section(untitled, "rf")
        self.assertEqual(status, "title")
        self.assertEqual(tc.words(rf)[2:], tc.words(prose(5)))
        self.assertEqual(tc.extract_section(untitled, "mda")[1], "title")

    def test_mention_inside_a_sentence_is_not_a_heading(self):
        body = prose(7, 300) + " as described in Item 7. of this report " + prose(8, 300)
        text = tc.html_to_text(f"<html><body><p>Item 1A. Risk Factors</p><p>{body}</p>"
                               "<p>Item 2. Properties</p></body></html>")
        self.assertGreater(tc.word_count(tc.extract_section(text, "rf")[0]), 600)


class Similarity(unittest.TestCase):
    def test_identical_is_one_disjoint_is_zero(self):
        a = tc.features(prose(1))
        b = tc.features(prose(1).upper().replace(".", " 2020, "))         # case, digits, punctuation
        self.assertEqual(tc.similarity(a, b), (1.0, 1.0, 0.0))
        c = tc.features(prose(1, vocab=[w + "zz" for w in VOCAB]))
        self.assertEqual(tc.similarity(a, c)[:2], (0.0, 0.0))

    def test_partial_change_and_length(self):
        base = prose(1, 1000)
        a, b = tc.features(base), tc.features(base + " " + prose(9, 250, [w + "q" for w in VOCAB]))
        cos, jac, dlen = tc.similarity(b, a)
        self.assertTrue(0.5 < cos < 1 and 0.5 < jac < 1)
        self.assertAlmostEqual(dlen, 0.25)
        shuffled = tc.features(" ".join(sorted(tc.words(base))))
        self.assertAlmostEqual(tc.cosine(a.tf, shuffled.tf), 1.0)         # bag of words: order-free
        self.assertLess(tc.jaccard(a.shingles, shuffled.shingles), 0.2)   # shingles see the order
        self.assertIsNone(tc.cosine(a.tf, tc.features("").tf))
        self.assertEqual(tc.words("Don't re-file 10-K/A in 2020"), ["don", "t", "re", "file", "k", "a", "in"])


ROWS = [("0001-12-000001", "10-K", "2012-02-20", "2012-02-20T21:30:00.000Z", "a12.htm"),
        ("0001-13-000001", "10-K", "2013-02-20", "2013-02-20T21:30:00.000Z", "a13.htm"),
        ("0001-13-000009", "10-K/A", "2013-04-01", "2013-04-01T12:00:00.000Z", "a13a.htm"),
        ("0001-13-000020", "8-K", "2013-07-01", "2013-07-01T12:00:00.000Z", "k.htm"),
        ("0001-14-000001", "10-K", "2014-06-10", "2014-06-10T20:30:28.000Z", "a14.htm")]
BUSINESS = prose(50, 900)
DOCS = [tenk(prose(1), prose(2), BUSINESS), tenk(prose(1), prose(2), BUSINESS), "<html>amendment</html>",
        "<html>8-K</html>", tenk(prose(1), prose(3), BUSINESS)]


class Pipeline(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.web = FakeWeb()
        self.lists, self.docs = clients(self.web, self.tmp.name)
        self.store = SignalStore(Path(self.tmp.name) / "signals.db")
        self.addCleanup(self.store.db.close)

    def run_batch(self, companies=None, **kw):
        n = len(self.web.calls)
        out = cmd.run_batch(self.store, self.lists, companies or {1: ["TST"]}, date(2012, 1, 1),
                            doc_client=self.docs, log=lambda s: None, **kw)
        out["urls"] = self.web.calls[n:]
        return out

    def rows(self):
        cur = self.store.db.execute("SELECT accession, status, prev_accession, cos_doc, cos_rf, cos_mda, "
                                    "rf_status, mda_status FROM textchange_filings ORDER BY filed")
        return cur.fetchall()

    def test_scores_signals_and_times(self):
        company(self.web, 1, ROWS, DOCS)
        out = self.run_batch({1: ["TST", "TST-B"]})
        self.assertEqual(out["status"], {"base": 1, "scored": 2})
        self.assertEqual(out["filings"], 3)                       # the 10-K/A and the 8-K are not read
        self.assertEqual(out["signals"], 12)                      # 2 filings x 3 kinds x 2 symbols
        rows = self.rows()
        self.assertEqual([r[1] for r in rows], ["base", "scored", "scored"])
        self.assertEqual(rows[1][2:6], ("0001-12-000001", 1.0, 1.0, 1.0))      # unchanged report
        self.assertEqual(rows[2][2], "0001-13-000001")
        self.assertEqual(rows[2][4], 1.0)                         # risk factors copied
        self.assertLess(rows[2][5], 0.9)                          # MD&A rewritten
        self.assertTrue(rows[2][5] < rows[2][3] < 1.0)            # whole document in between
        # acceptanceDateTime is UTC: 21:30Z in February is 16:30 EST, 20:30:28Z in June 16:30:28 EDT
        far = (datetime(2000, 1, 1), datetime(2100, 1, 1))
        got = self.store.query("TST", "lazy_sim", *far)
        self.assertEqual([ts for ts, _, _ in got], [datetime(2013, 2, 20, 16, 35), datetime(2014, 6, 10, 16, 35, 28)])
        self.assertEqual(got[0][1], 1.0)
        self.assertEqual(got[0][2]["prev_accession"], "0001-12-000001")
        self.assertEqual(got[0][2]["dlen"], 0.0)
        self.assertEqual(self.store.query("TST-B", "lazy_sim_rf", *far)[1][1], 1.0)
        mda = self.store.query("TST", "lazy_sim_mda", *far)
        self.assertEqual((len(mda), mda[1][2]["section_status"]), (2, "ok"))
        raw = self.store.db.execute("SELECT DISTINCT model, prompt_version, ts FROM signals "
                                    "WHERE kind='lazy_sim' ORDER BY ts").fetchall()
        self.assertEqual(raw[0], ("edgar", "v1", "2013-02-20T16:35:00.000000"))
        self.assertEqual(self.store.count()[0], 0)                # nothing in the items table

    def test_resume_skips_scored_filings(self):
        company(self.web, 1, ROWS[:2], DOCS[:2])
        first = self.run_batch()
        self.assertEqual(len([u for u in first["urls"] if "/Archives/" in u]), 2)
        again = self.run_batch()
        self.assertEqual((again["filings"], again["requests"], again["already_done"]), (0, 0, 2))
        # a new 10-K arrives: its predecessor is fetched again for the comparison, nothing older
        company(self.web, 1, ROWS, DOCS)
        self.lists = EdgarClient(Path(self.tmp.name) / "cache2", http=self.web, sleep=lambda s: None, max_rps=1000)
        third = self.run_batch()
        docs = [u.rsplit("/", 1)[-1] for u in third["urls"] if "/Archives/" in u]
        self.assertEqual(sorted(docs), ["a13.htm", "a14.htm"])
        self.assertEqual((third["filings"], third["status"]), (1, {"scored": 1}))
        self.assertEqual([r[1] for r in self.rows()], ["base", "scored", "scored"])
        self.assertEqual(self.run_batch()["requests"], 0)

    def test_failed_fetch_is_retried_and_missing_document_is_final(self):
        company(self.web, 1, ROWS, DOCS[:4] + [None])                     # 2014 document: 404
        bad = archive_url(1, ROWS[1][0], ROWS[1][4])
        self.web.fail.add(bad)
        out = self.run_batch()
        self.assertEqual(out["status"], {"base": 1, "error": 1, "not_found": 1})
        self.assertEqual(out["signals"], 0)
        self.web.fail.clear()
        out = self.run_batch()                                            # only the failed one is redone
        self.assertEqual((out["filings"], out["status"]), (1, {"scored": 1}))
        self.assertEqual([r[1] for r in self.rows()], ["base", "scored", "not_found"])
        self.assertEqual(self.run_batch()["requests"], 0)

    def test_gap_missing_sections_and_no_cache(self):
        rows = [ROWS[0], ("0001-15-000001", "10-K", "2015-02-20", "2015-02-20T21:30:00.000Z", "a15.htm"),
                ("0001-16-000001", "10-K", "2016-02-19", "", "a16.htm"),
                ("0001-17-000001", "10-K", "2017-02-21", "2017-02-21T21:30:00.000Z", "a17.htm")]
        docs = [DOCS[0], tenk(None, prose(2), BUSINESS, toc=False), tenk(prose(1), prose(2), BUSINESS),
                "<html><body><p>Incorporated by reference to the annual report.</p></body></html>"]
        company(self.web, 1, rows, docs)
        company(self.web, 2, [], [])
        out = self.run_batch({1: ["TST"], 2: ["NONE"], 3: ["UNLISTED"]})
        self.assertEqual(out["no_10k"], 1)
        got = self.rows()
        self.assertEqual([r[1] for r in got], ["base", "no_prev", "scored", "empty"])   # 3-year gap
        self.assertEqual(got[1][6:], ("missing", "ok"))
        self.assertIsNone(got[2][4])                              # risk factors missing a year earlier
        self.assertEqual(got[2][5], 1.0)
        far = (datetime(2000, 1, 1), datetime(2100, 1, 1))
        self.assertEqual(self.store.query("TST", "lazy_sim_rf", *far), [])
        # no acceptance time in the list: 17:30 on the filing date, plus the latency
        self.assertEqual(self.store.query("TST", "lazy_sim", *far)[0][0], datetime(2016, 2, 19, 17, 35))
        cached = [p.name for p in Path(self.tmp.name).rglob("*") if p.is_file()]
        self.assertFalse([n for n in cached if "a1" in n and "htm" in n], cached)       # documents not kept

    def test_cli_is_registered(self):
        sub = argparse.ArgumentParser().add_subparsers()
        cmd.register(sub, Path("/tmp/root"))
        a = sub.choices["text-change"].parse_args(["--start", "2014", "--symbols", "AAPL", "--signals-db", "x.db"])
        self.assertEqual((a.start, a.workers, a.max_rps, a.fn), ("2014", 8, 8, cmd.cmd_text_change))


if __name__ == "__main__":
    unittest.main()
