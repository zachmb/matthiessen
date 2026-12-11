"""Press-release EPS extraction and the live SUE path. No network, no model: EDGAR gets a fake
`http`, the LLM a fake client (or mtc.llm.Client with a fake transport)."""
import json
import unittest
from datetime import date, datetime, timedelta

from mtc import llm as llm_mod
from mtc.edgar import EdgarClient, compute_sue, quarterly_eps
from mtc.edgar import live, press
from mtc.edgar.press import (decide_regex, extract_eps, extract_eps_llm, extract_eps_regex,
                             html_to_text, verify_quote)
from mtc.signals import SignalStore


def table(rows, head=""):
    body = "".join("<tr>" + "".join(f"<td>{c}</td>" for c in r) + "</tr>" for r in rows)
    return f"{head}<table>{body}</table>"


def page(*parts):
    return "<html><head><title>x</title><style>td{}</style></head><body>" + "".join(parts) + "</body></html>"


HEAD_Q = [["", "Three Months Ended March 31,", "", ""], ["", "2026", "", "2025"]]
INCOME = table(HEAD_Q + [
    ["Revenue", "$", "1,250.5", "", "$", "1,100.2"],
    ["Net income", "$", "123.4", "", "$", "110.0"],
    ["Earnings per share:"],
    ["Basic", "$", "1.25", "", "$", "1.12"],
    ["Diluted", "$", "1.23", "", "$", "1.10"],
    ["Weighted average shares outstanding:"],
    ["Basic", "98,720", "", "98,214"],
    ["Diluted", "100,325", "", "100,000"],
], "<p>CONDENSED CONSOLIDATED STATEMENTS OF INCOME (in thousands, except per share data)</p>")
RECON = table(HEAD_Q + [
    ["GAAP diluted earnings per share", "$", "1.23", "", "$", "1.10"],
    ["Amortization of intangibles", "0.17", "", "0.15"],
    ["Non-GAAP diluted earnings per share", "$", "1.40", "", "$", "1.25"],
], "<p>RECONCILIATION OF GAAP TO NON-GAAP MEASURES</p>")
PROSE = ("<p>ACME Corp. (NYSE: ACME) today reported results for the first quarter ended March 31, 2026.</p>"
         "<p>First quarter net income was $123.4 million, or $1.23 per diluted share, compared to $110.0 million, "
         "or $1.10 per diluted share, in the prior year quarter. Adjusted diluted EPS was $1.40.</p>"
         "<p>For the full year, the company expects diluted EPS of $5.00 to $5.20.</p>")


def best(html, **kw):
    return extract_eps(html_to_text(html), **kw)


class HtmlToText(unittest.TestCase):
    def test_rows_become_lines_and_symbols_are_glued(self):
        t = html_to_text(page(table([["Diluted", "$", "(0.12", ")", "", "$", "0.05", "(340", ")%"]])))
        self.assertEqual(t, "Diluted | $(0.12) | $0.05 | (340)%")

    def test_footnotes_scripts_and_entities(self):
        t = html_to_text(page("<p>Net&nbsp;loss per share<sup>(1)</sup> was $(0.12)<script>var x = 1;</script></p>",
                              "<div>second &amp; last</div>"))
        self.assertEqual(t.split("\n"), ["Net loss per share was $(0.12)", "second & last"])

    def test_tables_are_fenced_by_blank_lines(self):
        t = html_to_text(page("<p>before</p>", table([["a", "1.00"]]), "<p>after</p>"))
        self.assertEqual(t.split("\n"), ["before", "", "a | 1.00", "", "after"])


class RegexTables(unittest.TestCase):
    def test_current_and_prior_columns_with_share_count_decoy(self):
        e = best(page(INCOME))
        self.assertEqual((e.value, e.confidence, e.method), (1.23, "medium", "table"))
        self.assertEqual(e.row_values, [1.23, 1.10])
        # the "Diluted" row under "Weighted average shares" is never a candidate
        self.assertEqual([c.value for c in e.candidates], [1.23])

    def test_table_and_sentence_agree_is_high(self):
        e = best(page(PROSE, INCOME, RECON))
        self.assertEqual((e.value, e.confidence, e.method), (1.23, "high", "table+text"))

    def test_non_gaap_rows_and_sentences_are_ignored(self):
        cands = extract_eps_regex(html_to_text(page(PROSE, INCOME, RECON)))
        self.assertNotIn(1.40, [c.value for c in cands])      # adjusted EPS, in the table and in the text
        self.assertNotIn(1.10, [c.value for c in cands])      # prior-year quarter
        self.assertNotIn(5.00, [c.value for c in cands])      # guidance
        self.assertTrue(all(c.value == 1.23 for c in cands))

    def test_parentheses_negative_and_loss_per_share_label(self):
        html = page(table(HEAD_Q + [["Net loss per share, basic and diluted", "$", "(0.12", ")", "$", "(0.31", ")"]]))
        e = best(html)
        self.assertEqual((e.value, e.confidence), (-0.12, "medium"))

    def test_quarter_columns_after_year_to_date_columns(self):
        head = [["", "Six Months Ended June 30,", "", "Three Months Ended June 30,", ""],
                ["", "2026", "2025", "2026", "2025"]]
        e = best(page(table(head + [["Diluted earnings per share", "2.10", "1.90", "1.05", "0.98"]])))
        self.assertEqual(e.value, 1.05)

    def test_older_year_first(self):
        head = [["", "Three Months Ended April 30,", "", "Nine Months Ended April 30,", ""],
                ["", "2025", "2026", "2025", "2026"]]
        e = best(page(table(head + [["Net loss per share - basic and diluted", "$(0.67)", "$(0.51)", "$(2.62)", "$(1.30)"]])))
        self.assertEqual(e.value, -0.51)

    def test_annual_only_table_gives_nothing(self):
        head = [["", "Year Ended December 31,", ""], ["", "2025", "2024"]]
        e = best(page(table(head + [["Diluted earnings per share", "4.90", "4.10"]])))
        self.assertIsNone(e.value)
        self.assertEqual(e.candidates, [])

    def test_annual_number_repeated_in_a_bullet_is_not_the_quarter(self):
        head = [["", "Twelve Months Ended September 30,", ""], ["", "2026", "2025"]]
        html = page("<p>Fully diluted earnings per share of $1.03, a decrease of 19%.</p>",
                    table(head + [["Earnings Per Share (Diluted)", "1.03", "1.27"]]))
        self.assertIsNone(best(html).regex_value)

    def test_total_beats_continuing_operations(self):
        rows = HEAD_Q + [["Diluted earnings per share from continuing operations", "1.10", "0.90"],
                         ["Diluted earnings per share", "1.16", "0.95"]]
        self.assertEqual(best(page(table(rows))).value, 1.16)

    def test_sub_rows_under_a_diluted_heading(self):
        rows = HEAD_Q + [["Diluted earnings per share:"], ["Continuing operations", "1.00", "0.90"],
                         ["Discontinued operations", "0.23", "0.05"], ["Net income", "1.23", "0.95"]]
        self.assertEqual(best(page(table(rows))).value, 1.23)

    def test_conflicting_tables_are_not_an_answer(self):
        other = table(HEAD_Q + [["Diluted earnings per share", "0.77", "0.70"]])
        e = best(page(INCOME, other))
        self.assertIsNone(e.value)
        self.assertEqual(e.confidence, "low")
        self.assertEqual(e.regex_value, 1.23)                 # the guess is kept for the model to confirm

    def test_prior_year_anchor_confirms_the_row(self):
        e = best(page(INCOME), prior_year_eps=1.10)
        self.assertEqual((e.value, e.confidence, e.method), (1.23, "high", "table+anchor"))
        e = best(page(INCOME, table(HEAD_Q + [["Diluted earnings per share", "0.77", "0.70"]])), prior_year_eps=1.10)
        self.assertEqual((e.value, e.confidence), (1.23, "high"))   # only the anchored row counts


class RegexSentences(unittest.TestCase):
    def one(self, sentence):
        return extract_eps(html_to_text(page(f"<p>{sentence}</p>")))

    def test_per_diluted_share(self):
        e = self.one("Third quarter net income was $12.3 million, or $0.45 per diluted share.")
        self.assertEqual((e.value, e.confidence, e.method), (0.45, "medium", "text"))

    def test_loss_in_words_is_negative(self):
        self.assertEqual(self.one("Net loss for the quarter was $5.2 million, or $0.12 per diluted share.").value, -0.12)
        self.assertEqual(self.one("Diluted net loss per share of $(0.12) for the second quarter.").value, -0.12)
        self.assertEqual(self.one("GAAP diluted loss per share was $0.12 in the quarter.").value, -0.12)

    def test_cents(self):
        self.assertEqual(self.one("The company earned $4.1 million, or 45 cents per diluted share, in the quarter.").value, 0.45)
        self.assertEqual(self.one("Net loss was $2.0 million, or 7 cents per diluted share.").value, -0.07)

    def test_label_then_amount(self):
        self.assertEqual(self.one("Second quarter diluted EPS of $2.31, up 12% from last year.").value, 2.31)
        self.assertEqual(self.one("GAAP diluted earnings per share were $1.07 for the first quarter.").value, 1.07)

    def test_decoys(self):
        for s in ("Adjusted diluted EPS was $1.40 for the quarter.",
                  "Non-GAAP net income was $14.0 million, or $1.40 per diluted share.",
                  "Core earnings were $0.52 per diluted share.",
                  "The board declared a quarterly dividend of $0.25 per share.",
                  "The offering of 2,000,000 shares was priced at $3.00 per share.",
                  "The company expects third quarter diluted EPS of $1.10 to $1.20.",
                  "Restructuring charges were $4.0 million, or $0.09 per diluted share.",
                  "Full year net income was $50.0 million, or $5.00 per diluted share.",
                  "Basic earnings per share were $0.56 for the second quarter."):
            self.assertIsNone(self.one(s).regex_value, s)

    def test_prior_period_amount_is_skipped(self):
        cands = extract_eps_regex("Net loss was $30.7 million, or $0.80 per diluted share, for the fourth quarter of 2025, "
                                  "compared to a net loss of $64.1 million, or $1.71 per diluted share, for the fourth quarter of 2024.")
        self.assertEqual([c.value for c in cands], [-0.80])

    def test_sentence_broken_over_lines(self):
        e = extract_eps("Net Loss Per Share: GAAP diluted net loss per share of $0.51, compared\n"
                        "to a GAAP diluted net loss per share of $0.67 in the third quarter of fiscal 2025.")
        self.assertEqual(e.value, -0.51)


class FakeLLM:
    def __init__(self, reply):
        self.reply, self.prompts = reply, []

    def ask_json(self, prompt, schema_hint=None, **kw):
        self.prompts.append(prompt)
        if isinstance(self.reply, Exception):
            raise self.reply
        return self.reply


def answer(value, quote, gaap=True, period="2026-03-31"):
    return {"gaap_diluted_eps_current_quarter": value, "period_end": period, "is_gaap": gaap, "quote": quote}


class LLMPath(unittest.TestCase):
    TEXT = html_to_text(page(PROSE, INCOME, RECON))

    def test_verified_answer(self):
        a = extract_eps_llm(self.TEXT, FakeLLM(answer(1.23, "Diluted | $1.23 | $1.10")))
        self.assertEqual((a.value, a.period_end), (1.23, date(2026, 3, 31)))

    def test_hallucinated_quote_is_rejected(self):
        fake = FakeLLM(answer(1.31, "Diluted earnings per share were $1.31 for the quarter"))
        self.assertIsNone(extract_eps_llm(self.TEXT, fake))
        self.assertEqual(verify_quote(self.TEXT, "Diluted earnings per share were $1.31", 1.31), "quote not found in the text")

    def test_real_quote_without_the_number_is_rejected(self):
        self.assertIsNone(extract_eps_llm(self.TEXT, FakeLLM(answer(1.32, "Diluted | $1.23 | $1.10"))))

    def test_non_gaap_answers_are_rejected(self):
        self.assertIsNone(extract_eps_llm(self.TEXT, FakeLLM(answer(1.40, "Adjusted diluted EPS was $1.40."))))
        self.assertIsNone(extract_eps_llm(self.TEXT, FakeLLM(answer(1.23, "Diluted | $1.23 | $1.10", gaap=False))))
        self.assertIsNone(extract_eps_llm(self.TEXT, FakeLLM(answer(None, ""))))

    def test_sign_must_match_the_quote(self):
        text = "Net loss per share, basic and diluted | $(0.12) | $(0.31)\nDiluted EPS | $0.12 | $0.31"
        self.assertIsNone(verify_quote(text, "Net loss per share, basic and diluted | $(0.12) | $(0.31)", -0.12))
        self.assertIsNotNone(verify_quote(text, "Diluted EPS | $0.12 | $0.31", -0.12))
        self.assertIsNotNone(verify_quote(text, "Net loss per share, basic and diluted | $(0.12)", 0.12))
        self.assertIsNone(verify_quote("a net loss of 12 cents per share", "net loss of 12 cents per share", -0.12))

    def test_regex_high_does_not_call_the_model(self):
        fake = FakeLLM(answer(9.99, "nope"))
        e = extract_eps(self.TEXT, fake)
        self.assertEqual((e.value, e.confidence, fake.prompts), (1.23, "high", []))

    def test_agreement_raises_medium_to_high(self):
        text = html_to_text(page(INCOME))
        e = extract_eps(text, FakeLLM(answer(1.23, "Diluted | $1.23 | $1.10")))
        self.assertEqual((e.value, e.confidence, e.method), (1.23, "high", "regex+llm"))

    def test_disagreement_is_no_signal(self):
        text = html_to_text(page(INCOME))
        with self.assertLogs("mtc.edgar.press", level="INFO") as logs:
            e = extract_eps(text, FakeLLM(answer(1.25, "Basic | $1.25 | $1.12")))
        self.assertIsNone(e.value)
        self.assertEqual((e.method, e.regex_value, e.llm_value), ("disagree", 1.23, 1.25))
        self.assertTrue(any("disagree" in m for m in logs.output))

    def test_model_resolves_conflicting_tables(self):
        text = html_to_text(page(INCOME, table(HEAD_Q + [["Diluted earnings per share", "0.77", "0.70"]])))
        self.assertIsNone(extract_eps(text).value)
        e = extract_eps(text, FakeLLM(answer(0.77, "Diluted earnings per share | 0.77 | 0.70")))
        self.assertEqual((e.value, e.confidence, e.method), (0.77, "medium", "regex+llm"))

    def test_model_alone_needs_a_verified_quote(self):
        text = "Our profit for the period came to $0.45 for each diluted share outstanding."
        self.assertIsNone(extract_eps(text).regex_value)
        e = extract_eps(text, FakeLLM(answer(0.45, "came to $0.45 for each diluted share")))
        self.assertEqual((e.value, e.confidence, e.method), (0.45, "medium", "llm"))
        e = extract_eps(text, FakeLLM(answer(0.54, "came to $0.54 for each diluted share")))
        self.assertIsNone(e.value)

    def test_hallucination_does_not_override_or_confirm(self):
        text = html_to_text(page(INCOME))
        e = extract_eps(text, FakeLLM(answer(1.50, "Diluted | $1.50 | $1.10")))     # quote is not in the text
        self.assertEqual((e.value, e.confidence, e.method), (1.23, "medium", "table"))
        self.assertIn("no verified answer", e.reason)

    def test_model_failure_falls_back_to_regex(self):
        text = html_to_text(page(INCOME))
        with self.assertLogs("mtc.edgar.press", level="WARNING"):
            e = extract_eps(text, FakeLLM(llm_mod.LLMError("all endpoints failed")))
        self.assertEqual((e.value, e.confidence), (1.23, "medium"))

    def test_through_the_real_client(self):
        seen = []

        def transport(url, headers, body, timeout):
            seen.append(body)
            reply = json.dumps(answer(1.23, "Diluted | $1.23 | $1.10"))
            return {"choices": [{"message": {"content": "Sure.\n```json\n" + reply + "\n```"}}]}

        client = llm_mod.Client(urls="http://mini:4000/v1", key="k", cache_dir=None, transport=transport)
        e = extract_eps(html_to_text(page(INCOME)), client)
        self.assertEqual((e.value, e.confidence), (1.23, "high"))
        self.assertEqual(seen[0]["temperature"], 0.0)
        self.assertIn("Diluted | $1.23 | $1.10", seen[0]["messages"][-1]["content"])
        self.assertIn("gaap_diluted_eps_current_quarter", seen[0]["messages"][-1]["content"])

    def test_excerpt_keeps_the_eps_rows_of_a_long_release(self):
        filler = "\n".join(f"Paragraph {i} about operations and strategy." for i in range(2000))
        ex = press.llm_excerpt(filler + "\n" + html_to_text(page(INCOME)))
        self.assertLess(len(ex), 16000)
        self.assertIn("Diluted | $1.23 | $1.10", ex)
        self.assertIn("2026 | 2025", ex)


# ---- live -------------------------------------------------------------------------------------
Q_ENDS = {1: ("01-01", "03-31"), 2: ("04-01", "06-30"), 3: ("07-01", "09-30"), 4: ("10-01", "12-31")}
Q_FILED = {1: "{y}-05-05", 2: "{y}-08-05", 3: "{y}-11-05", 4: "{y1}-02-20"}


def qfact(y, q, val, filed=None, accn=None):
    s, e = Q_ENDS[q]
    filed = filed or Q_FILED[q].format(y=y, y1=y + 1)
    return {"start": f"{y}-{s}", "end": f"{y}-{e}", "val": val, "accn": accn or f"acc-{filed}", "fy": y,
            "fp": f"Q{q}", "form": "10-Q", "filed": filed}


def facts_json(rows):
    return {"cik": 1, "entityName": "Test Co", "facts": {"us-gaap": {"EarningsPerShareDiluted": {
        "units": {"USD/shares": rows}}}}}


EPS = [1.00, 1.10, 1.30, 0.90, 1.05, 1.22, 1.28, 1.01, 1.20, 1.15, 1.45, 1.12, 1.31, 1.40]   # 2022Q1 .. 2025Q2


def history(n):
    return [qfact(2022 + i // 4, i % 4 + 1, v) for i, v in enumerate(EPS[:n])]


class LiveSue(unittest.TestCase):
    def test_equals_backtest_sue_given_the_same_eps(self):
        accepted = datetime(2025, 7, 24, 16, 30, 12)
        full, splits = quarterly_eps(facts_json(history(14)))
        full[-1].announced = accepted
        want = compute_sue("T", 1, full, splits)[-1]
        self.assertIsNotNone(want.sue)
        hist, hsplits = quarterly_eps(facts_json(history(13)))          # what XBRL holds on release day
        got, why = live.live_event("T", 1, hist, hsplits, EPS[13], accepted)
        self.assertEqual(why, "")
        self.assertEqual(got.period_end, want.period_end)
        self.assertAlmostEqual(got.sue, want.sue, places=12)
        self.assertEqual((got.eps_lag4, got.ue, got.ue_std, got.n_hist), (want.eps_lag4, want.ue, want.ue_std, want.n_hist))
        self.assertEqual(live.prior_year_eps(hist, hsplits, accepted.date()), EPS[9])

    def test_same_split_handling(self):
        # a 2-for-1 split shows up in the 2024-Q3 10-Q, which re-reports 2023-Q3 at half
        rows = history(10) + [qfact(2023, 3, EPS[6] / 2, filed="2024-11-05")]
        post = [v / 2 for v in EPS[10:14]]
        rows += [qfact(2024, 3, post[0]), qfact(2024, 4, post[1]), qfact(2025, 1, post[2])]
        accepted = datetime(2025, 7, 24, 16, 30)
        full, splits = quarterly_eps(facts_json(rows + [qfact(2025, 2, post[3])]))
        self.assertEqual(splits, [(date(2024, 11, 5), 2.0)])
        full[-1].announced = accepted
        want = compute_sue("T", 1, full, splits)[-1]
        hist, hsplits = quarterly_eps(facts_json(rows))
        got, _ = live.live_event("T", 1, hist, hsplits, post[3], accepted)
        self.assertAlmostEqual(got.sue, want.sue, places=12)
        self.assertAlmostEqual(got.eps_lag4, EPS[9] / 2)

    def test_quarter_must_be_open(self):
        hist, splits = quarterly_eps(facts_json(history(13)))
        ev, why = live.live_event("T", 1, hist, splits, 1.4, datetime(2025, 6, 20, 16, 30))
        self.assertIsNone(ev)
        self.assertIn("before the next quarter end", why)
        ev, why = live.live_event("T", 1, hist, splits, 1.4, datetime(2026, 1, 20, 16, 30))
        self.assertIsNone(ev)
        self.assertIn("days old", why)
        self.assertEqual(live.live_event("T", 1, [], [], 1.0, datetime(2025, 7, 24))[1], "no EPS history in XBRL")

    def test_period_end_hint_from_the_release(self):
        hist, splits = quarterly_eps(facts_json(history(13)))
        ev, _ = live.live_event("T", 1, hist, splits, 1.4, datetime(2025, 7, 24, 16, 30), date(2025, 6, 28))
        self.assertEqual(ev.period_end, date(2025, 6, 28))
        ev, _ = live.live_event("T", 1, hist, splits, 1.4, datetime(2025, 7, 24, 16, 30), date(2024, 6, 30))
        self.assertEqual(ev.period_end, date(2025, 6, 30))            # an implausible hint is ignored

    def test_split_suspect(self):
        self.assertIsNone(live.split_suspect([1.40, 1.15], 1.40, 1.15))        # release shows the number on file
        self.assertEqual(live.split_suspect([0.70, 0.575], 0.70, 1.15), 2.0)   # ... shows half of it
        self.assertIsNone(live.split_suspect([1.40, 1.02], 1.40, 1.15))        # restated, not a split
        self.assertIsNone(live.split_suspect([1.40], 1.40, 1.15))


FEED = """<?xml version="1.0" encoding="ISO-8859-1" ?>
<feed xmlns="http://www.w3.org/2005/Atom"><title>Latest Filings</title>
{entries}</feed>"""
ENTRY = """<entry><title>{form} - {name} ({cik:010d}) (Filer)</title>
<link rel="alternate" type="text/html" href="https://www.sec.gov/Archives/edgar/data/{cik}/x-index.htm"/>
<summary type="html">&lt;b&gt;Filed:&lt;/b&gt; 2025-07-24 &lt;b&gt;AccNo:&lt;/b&gt; {acc} &lt;b&gt;Size:&lt;/b&gt; 1 MB
{items}</summary>
<updated>{updated}</updated><category scheme="https://www.sec.gov/" label="form type" term="{form}"/>
<id>urn:tag:sec.gov,2008:accession-number={acc}</id></entry>"""


def entry(cik, acc, updated, items=("2.02", "9.01"), form="8-K", name="Test Co"):
    return ENTRY.format(cik=cik, acc=acc, updated=updated, form=form, name=name,
                        items="".join(f"&lt;br&gt;Item {i}: Something\n" for i in items))


HEADERS = """<html><body><pre>&lt;DOCUMENT&gt;
&lt;TYPE&gt;8-K
&lt;SEQUENCE&gt;1
&lt;FILENAME&gt;t-8k.htm
&lt;DESCRIPTION&gt;8-K
&lt;/DOCUMENT&gt;
&lt;DOCUMENT&gt;
&lt;TYPE&gt;EX-99.1
&lt;SEQUENCE&gt;2
&lt;FILENAME&gt;q2release.htm
&lt;DESCRIPTION&gt;PRESS RELEASE
&lt;/DOCUMENT&gt;
&lt;DOCUMENT&gt;
&lt;TYPE&gt;EX-99.2
&lt;SEQUENCE&gt;3
&lt;FILENAME&gt;slides.htm
&lt;/DOCUMENT&gt;</pre></body></html>"""

HEAD_Q2 = [["", "Three Months Ended June 30,", "", ""], ["", "2025", "", "2024"]]
RELEASE = page("<p>Test Co today reported results for the quarter ended June 30, 2025. Second quarter net income was "
               "$14.0 million, or $1.40 per diluted share.</p>",
               table(HEAD_Q2 + [["Earnings per share:"], ["Basic", "1.42", "1.17"], ["Diluted", "1.40", "1.15"]]))


class FakeEdgar:
    """URL substring -> body. Counts requests."""

    def __init__(self, routes):
        self.routes, self.urls = routes, []

    def __call__(self, url, headers):
        self.urls.append(url)
        for key, body in self.routes.items():
            if key in url:
                return 200, body if isinstance(body, bytes) else body.encode()
        return 404, b""


class LivePipeline(unittest.TestCase):
    ACC = "0000000001-25-000077"

    def client(self, tmp, release=RELEASE, feed=None, n_hist=13):
        feed = feed or FEED.format(entries=entry(1, self.ACC, "2025-07-24T16:30:12-04:00"))
        self.http = FakeEdgar({
            "action=getcurrent": feed,
            "companyfacts/CIK0000000001": json.dumps(facts_json(history(n_hist))),
            "index.json": json.dumps({"directory": {"item": [{"name": "t-8k.htm", "size": "900"},
                                                              {"name": "q2release.htm", "size": "9000"},
                                                              {"name": "slides.htm", "size": "9000"}]}}),
            "-index-headers.html": HEADERS,
            "q2release.htm": release,
        })
        return EdgarClient(tmp, http=self.http, sleep=lambda s: None)

    def setUp(self):
        import tempfile
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = self._tmp.name

    def test_parse_feed_and_filter(self):
        feed = FEED.format(entries="".join([
            entry(1, self.ACC, "2025-07-24T16:30:12-04:00"),
            entry(1, "0000000001-25-000078", "2025-07-24T16:31:00-04:00", items=("8.01",)),         # not earnings
            entry(2, "0000000002-25-000001", "2025-07-24T16:32:00-04:00"),                           # not in universe
            entry(3, "0000000003-25-000001", "2025-07-24T16:33:00-04:00", form="8-K/A"),            # amendment
            entry(3, "0000000003-25-000002", "2025-07-24T07:00:00-04:00"),                           # before `since`
            entry(3, "0000000003-25-000003", "2025-01-24T21:35:00Z"),                                # UTC form, winter
        ]))
        got = live.parse_feed(feed.encode("latin-1"))
        self.assertEqual(len(got), 6)
        self.assertEqual(got[0]["accepted"], datetime(2025, 7, 24, 16, 30, 12))      # naive Eastern
        self.assertEqual(got[5]["accepted"], datetime(2025, 1, 24, 16, 35))
        self.assertEqual(got[0]["items"], ["2.02", "9.01"])
        c = self.client(self.tmp, feed=feed)
        rels = live.poll_new_releases(c, {"TEST": 1, "TESTB": 1, "OTHER": 3}, datetime(2025, 7, 24, 12, 0))
        self.assertEqual([(r.symbol, r.accession) for r in rels], [("TEST", self.ACC)])

    def test_feed_is_never_served_from_the_cache(self):
        c = self.client(self.tmp)
        live.poll_new_releases(c, {"TEST": 1}, datetime(2025, 7, 24))
        live.poll_new_releases(c, {"TEST": 1}, datetime(2025, 7, 24))
        self.assertEqual(sum("getcurrent" in u for u in self.http.urls), 2)

    def test_end_to_end_writes_both_kinds(self):
        c = self.client(self.tmp)
        store = SignalStore()
        seen = set()
        res = live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24), seen=seen)
        self.assertEqual([r.status for r in res], ["written"])
        r = res[0]
        self.assertEqual((r.extraction.value, r.extraction.confidence), (1.40, "high"))
        full, splits = quarterly_eps(facts_json(history(14)))
        full[-1].announced = datetime(2025, 7, 24, 16, 30, 12)
        want = compute_sue("TEST", 1, full, splits)[-1]
        ts = datetime(2025, 7, 24, 16, 35, 12)
        for kind in ("sue_live", "sue"):
            rows = store.query("TEST", kind, datetime(2025, 7, 1), datetime(2025, 8, 1))
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0][0], ts)                                         # acceptance + 5 minutes
            self.assertAlmostEqual(rows[0][1], want.sue, places=12)
            self.assertEqual(rows[0][2]["period_end"], "2025-06-30")
            self.assertEqual(rows[0][2]["accession"], self.ACC)
        ids = {r[0] for r in store.db.execute("SELECT item_id FROM signals WHERE model='live'")}
        self.assertEqual(ids, {"sue:1:2025-06-30", "sue_live:1:2025-06-30"})          # same id write_sue will use
        # second poll: nothing new; a fresh process (empty `seen`) does not rewrite the quarter
        self.assertEqual(live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24), seen=seen), [])
        again = live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24), now=datetime(2025, 7, 25, 9, 0))
        self.assertEqual((again[0].status, store.count()[1]), ("skipped", 2))
        self.assertEqual(store.query("TEST", "sue", datetime(2025, 7, 1), datetime(2025, 8, 1))[0][0], ts)

    def test_xbrl_row_supersedes_the_live_row(self):
        from mtc.edgar import write_sue
        c = self.client(self.tmp)
        store = SignalStore()
        live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24))
        full, splits = quarterly_eps(facts_json(history(13) + [qfact(2025, 2, 1.41)]))   # the 10-Q says 1.41
        full[-1].announced = datetime(2025, 7, 24, 16, 30, 12)
        ev = compute_sue("TEST", 1, full, splits)[-1]
        write_sue(store, [ev])
        rows = store.query("TEST", "sue", datetime(2025, 7, 1), datetime(2025, 8, 1))
        self.assertEqual(len(rows), 1)                                               # one signal, not two
        self.assertEqual(rows[0][2]["eps"], 1.41)
        self.assertEqual(len(SignalStore.query(_with_model(store, "live"), "TEST", "sue",
                                               datetime(2025, 7, 1), datetime(2025, 8, 1))), 1)

    def test_late_discovery_is_stamped_now(self):
        c = self.client(self.tmp)
        store = SignalStore()
        now = datetime(2025, 7, 24, 18, 2)
        res = live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24), now=lambda: now)
        self.assertEqual(res[0].ts, now)

    def test_no_confident_eps_writes_nothing(self):
        decoy = page("<p>Adjusted diluted EPS was $1.55 for the second quarter.</p>")
        c = self.client(self.tmp, release=decoy)
        store = SignalStore()
        res = live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24))
        self.assertEqual((res[0].status, store.count()[1]), ("no-eps", 0))

    def test_possible_split_is_skipped(self):
        halved = page(table(HEAD_Q2 + [["Diluted earnings per share", "0.70", "0.575"]]),
                      "<p>Second quarter net income was $14.0 million, or $0.70 per diluted share.</p>")
        c = self.client(self.tmp, release=halved)
        store = SignalStore()
        res = live.run_once(c, {"TEST": 1}, store, datetime(2025, 7, 24))
        self.assertEqual((res[0].status, store.count()[1]), ("skipped", 0))
        self.assertIn("split", res[0].reason)

    def test_short_history_gives_no_sue(self):
        c = self.client(self.tmp, n_hist=5)
        store = SignalStore()
        release_q2_2023 = FEED.format(entries=entry(1, self.ACC, "2023-07-24T16:30:00-04:00"))
        self.http.routes["action=getcurrent"] = release_q2_2023
        res = live.run_once(c, {"TEST": 1}, store, datetime(2023, 7, 24))
        self.assertEqual((res[0].status, store.count()[1]), ("no-sue", 0))

    def test_exhibit_lookup(self):
        docs = press.parse_index_headers(HEADERS)
        self.assertEqual([(d["type"], d["name"]) for d in docs],
                         [("8-K", "t-8k.htm"), ("EX-99.1", "q2release.htm"), ("EX-99.2", "slides.htm")])
        self.assertEqual(press.pick_exhibit(docs)["name"], "q2release.htm")
        self.assertIsNone(press.pick_exhibit(docs[:1]))
        c = self.client(self.tmp)
        url, how = press.find_exhibit(c, 1, self.ACC)
        self.assertEqual((url, how), ("https://www.sec.gov/Archives/edgar/data/1/000000000125000077/q2release.htm", "EX-99.1"))


def _with_model(store, model):
    store2 = SignalStore.__new__(SignalStore)
    store2.__dict__.update(store.__dict__)
    store2.model = model
    return store2


class Harness(unittest.TestCase):
    def test_summary_counts(self):
        def row(status, got, truth, derived=False, conf="high", half="dev"):
            return {"status": status, "got": got, "truth": truth, "derived": derived, "confidence": conf,
                    "half": half, "method": "table", "category": "sign" if status == "wrong" else ""}
        rows = [row("correct", 1.0, 1.0), row("wrong", -1.0, 1.0, conf="medium"), row("no-answer", None, 0.5),
                row("wrong", 0.52, 0.5, derived=True), row("no-exhibit", None, 0.1), row("fetch-error", None, 0.1)]
        s = press.summarize(rows)
        self.assertEqual((s["n"], s["reachable"], s["answered"], s["correct"]), (6, 5, 3, 1))
        self.assertAlmostEqual(s["coverage"], 3 / 5)
        self.assertEqual((s["reported"]["answered"], s["reported"]["correct"]), (2, 1))
        self.assertEqual((s["derived_q4"]["correct"], s["derived_q4"]["within_5c"]), (0, 1.0))
        self.assertEqual(s["wrong_by_category"], {"sign": 2})

    def test_halves_are_stable(self):
        self.assertEqual(press.half_of("0000320193-26-000005"), press.half_of("0000320193-26-000005"))
        halves = {press.half_of(f"0000000001-25-{i:06d}") for i in range(40)}
        self.assertEqual(halves, {"dev", "holdout"})

    def test_classify_error(self):
        s = press.Sample("T", 1, "a", date(2025, 6, 30), 1.40, "EarningsPerShareDiluted", False, 1, 1.15, "dev",
                         {"basic": 1.42, "long": [2.71], "prev_q": 1.31})
        self.assertEqual(press.classify_error(s, -1.40), "sign")
        self.assertEqual(press.classify_error(s, 1.42), "basic instead of diluted")
        self.assertEqual(press.classify_error(s, 1.15), "prior-year quarter")
        self.assertEqual(press.classify_error(s, 2.71), "year-to-date / full-year column")
        self.assertEqual(press.classify_error(s, 1.31), "previous quarter")
        self.assertEqual(press.classify_error(s, 0.70), "share basis (split)")


if __name__ == "__main__":
    unittest.main()
