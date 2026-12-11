"""SEC bulk insider data sets -> signals. Fixtures are tiny TSVs shaped like the real tables."""
import io
import tempfile
import unittest
import zipfile
from datetime import date, datetime
from pathlib import Path

from mtc.edgar import insider_bulk as ib
from mtc.edgar.tickers import parse as parse_tickers
from mtc.signals.store import SignalStore

SUB_COLS = ("ACCESSION_NUMBER FILING_DATE PERIOD_OF_REPORT DATE_OF_ORIG_SUB NO_SECURITIES_OWNED "
            "NOT_SUBJECT_SEC16 FORM3_HOLDINGS_REPORTED FORM4_TRANS_REPORTED DOCUMENT_TYPE ISSUERCIK "
            "ISSUERNAME ISSUERTRADINGSYMBOL REMARKS").split()
OWN_COLS = ("ACCESSION_NUMBER RPTOWNERCIK RPTOWNERNAME RPTOWNER_RELATIONSHIP RPTOWNER_TITLE RPTOWNER_TXT "
            "RPTOWNER_STREET1 RPTOWNER_STREET2 RPTOWNER_CITY RPTOWNER_STATE RPTOWNER_ZIPCODE "
            "RPTOWNER_STATE_DESC FILE_NUMBER").split()
TRN_COLS = ("ACCESSION_NUMBER NONDERIV_TRANS_SK SECURITY_TITLE SECURITY_TITLE_FN TRANS_DATE TRANS_DATE_FN "
            "DEEMED_EXECUTION_DATE DEEMED_EXECUTION_DATE_FN TRANS_FORM_TYPE TRANS_CODE EQUITY_SWAP_INVOLVED "
            "EQUITY_SWAP_TRANS_CD_FN TRANS_TIMELINESS TRANS_TIMELINESS_FN TRANS_SHARES TRANS_SHARES_FN "
            "TRANS_PRICEPERSHARE TRANS_PRICEPERSHARE_FN TRANS_ACQUIRED_DISP_CD TRANS_ACQUIRED_DISP_CD_FN "
            "SHRS_OWND_FOLWNG_TRANS SHRS_OWND_FOLWNG_TRANS_FN VALU_OWND_FOLWNG_TRANS VALU_OWND_FOLWNG_TRANS_FN "
            "DIRECT_INDIRECT_OWNERSHIP DIRECT_INDIRECT_OWNERSHIP_FN NATURE_OF_OWNERSHIP "
            "NATURE_OF_OWNERSHIP_FN").split()


def _tsv(cols, rows) -> str:
    lines = ["\t".join(cols)]
    for r in rows:
        lines.append("\t".join(str(r.get(c, "")) for c in cols))
    return "\n".join(lines) + "\n"


class Fixture:
    """Builds the three tables. Dates are given as SEC writes them: '05-MAR-2020'."""

    def __init__(self):
        self.sub, self.own, self.trn, self._sk = [], [], [], 0

    def filing(self, acc, filed, owners, form="4", cik=1111, symbol="ACME", orig=""):
        """owners: [(cik, name, relationship, title)]"""
        self.sub.append({"ACCESSION_NUMBER": acc, "FILING_DATE": filed, "DATE_OF_ORIG_SUB": orig,
                         "DOCUMENT_TYPE": form, "ISSUERCIK": f"{cik:010d}", "ISSUERNAME": "Acme Corp",
                         "ISSUERTRADINGSYMBOL": symbol})
        for ocik, name, rel, title in owners:
            self.own.append({"ACCESSION_NUMBER": acc, "RPTOWNERCIK": f"{ocik:010d}", "RPTOWNERNAME": name,
                             "RPTOWNER_RELATIONSHIP": rel, "RPTOWNER_TITLE": title})
        return self

    def trade(self, acc, code, traded, shares, price, ad=None):
        self._sk += 1
        self.trn.append({"ACCESSION_NUMBER": acc, "NONDERIV_TRANS_SK": self._sk, "SECURITY_TITLE": "Common Stock",
                         "TRANS_DATE": traded, "TRANS_FORM_TYPE": "4", "TRANS_CODE": code,
                         "TRANS_SHARES": shares, "TRANS_PRICEPERSHARE": price,
                         "TRANS_ACQUIRED_DISP_CD": ad or ("D" if code in ("S", "F") else "A")})
        return self

    def buy(self, acc, filed, ocik, traded=None, shares=100, price=10.0, rel="Director", title="", **kw):
        """One original filing with one purchase by one owner."""
        self.filing(acc, filed, [(ocik, f"Owner {ocik}", rel, title)], **kw)
        return self.trade(acc, "P", traded or filed, shares, price)

    def tables(self):
        return _tsv(SUB_COLS, self.sub), _tsv(OWN_COLS, self.own), _tsv(TRN_COLS, self.trn)

    def parse(self):
        s, o, t = self.tables()
        return ib.parse_tables(io.StringIO(s), io.StringIO(o), io.StringIO(t))

    def signals(self, symbols=None, **kw):
        sigs, st = ib.build_signals(self.parse()[0], symbols, **kw)
        return sigs, st


def _kind(signals, kind):
    return [s for s in signals if s.kind == kind]


class SmallParsers(unittest.TestCase):
    def test_dates_and_quarters(self):
        self.assertEqual(ib.parse_date("31-JAN-2013"), date(2013, 1, 31))
        self.assertEqual(ib.parse_date("05-sep-2026"), date(2026, 9, 5))
        self.assertIsNone(ib.parse_date(""))
        self.assertIsNone(ib.parse_date("2013-01-31"))
        self.assertEqual(ib.parse_quarter("2013Q1"), (2013, 1))
        self.assertEqual(ib.parse_quarter("2026q3"), (2026, 3))
        with self.assertRaises(ValueError):
            ib.parse_quarter("2013Q5")
        self.assertEqual(ib.quarter_range((2013, 3), (2014, 2)), [(2013, 3), (2013, 4), (2014, 1), (2014, 2)])
        self.assertEqual(ib.quarter_start((2014, 4)), date(2014, 10, 1))

    def test_relationship(self):
        self.assertEqual(ib.relationship("Director,Officer"), (True, True, False))
        self.assertEqual(ib.relationship("TenPercentOwner"), (False, False, True))
        self.assertEqual(ib.relationship("DirectorOther"), (True, False, False))       # no comma before Other
        self.assertEqual(ib.relationship("Officer,TenPercentOwnerOther"), (False, True, True))
        self.assertEqual(ib.relationship("Other"), (False, False, False))

    def test_dataset_urls(self):
        html = ('<a href="/files/structureddata/data/insider-transactions-data-sets/2013q1_form345.zip">x</a>'
                '<a href="/files/datastandardsinnovation/data/insider-transactions-data-sets/2026q3_form345.zip">'
                '<a href="/files/insider_transactions_readme.pdf">')
        urls = ib.dataset_urls(html)
        self.assertEqual(sorted(urls), [(2013, 1), (2026, 3)])
        self.assertEqual(urls[(2026, 3)], "https://www.sec.gov/files/datastandardsinnovation/data/"
                                          "insider-transactions-data-sets/2026q3_form345.zip")


class Symbols(unittest.TestCase):
    def test_norm_symbol(self):
        for raw, want in [("aapl", "AAPL"), (" WAL ", "WAL"), ("(CHFC)", "CHFC"), ("BRK.B", "BRK.B"),
                          ("brk-b", "BRK.B"), ("BRK/B", "BRK.B"), ("BRK B", "BRK.B"), ("NYSE: KRC", "KRC"),
                          ("NASDAQ:RMR", "RMR"), ("NYSE/TRN", "TRN"), ("WLY, WLYB", "WLY"),
                          ("Z AND ZG", "Z"), ("MOGA/MOGB", "MOGA"), ("HBIA.PK", "HBIA"), ("N O G", "NOG"),
                          ("BIO BIO.B", "BIO"), ("N/A", ""), ("None", ""), ("[NONE]", ""), ("", ""),
                          ("1314152", "")]:
            self.assertEqual(ib.norm_symbol(raw), want, raw)

    def _map(self):
        return ib.SymbolMap(parse_tickers({
            "0": {"cik_str": 1326801, "ticker": "META", "title": "Meta Platforms"},
            "1": {"cik_str": 1652044, "ticker": "GOOGL", "title": "Alphabet"},
            "2": {"cik_str": 1652044, "ticker": "GOOG", "title": "Alphabet"},
            "3": {"cik_str": 1067983, "ticker": "BRK-B", "title": "Berkshire"},
            "4": {"cik_str": 1067983, "ticker": "BRK-A", "title": "Berkshire"},
            "5": {"cik_str": 42, "ticker": "ACME", "title": "New Acme"}}, None))

    def test_cik_beats_the_reported_symbol(self):
        m = self._map()
        self.assertEqual(m.lookup(1326801, "FB"), ("META", "cik"))             # renamed since the filing
        self.assertEqual(m.lookup(1652044, "GOOG"), ("GOOG", "cik"))           # reported class is current
        self.assertEqual(m.lookup(1652044, "nonsense"), ("GOOGL", "cik"))      # else the first listed
        self.assertEqual(m.lookup(1067983, "BRK.A"), ("BRK.A", "cik"))         # dash -> dot style
        self.assertEqual(m.lookup(1067983, "brk-b"), ("BRK.B", "cik"))

    def test_unknown_cik_falls_back_to_reported_unless_recycled(self):
        m = self._map()
        self.assertEqual(m.lookup(999, "(oldco)"), ("OLDCO", "reported"))      # delisted, ticker unused
        self.assertEqual(m.lookup(999, "ACME"), ("", ""))                      # ACME is another company now
        self.assertEqual(m.lookup(999, "N/A"), ("", ""))
        self.assertEqual(ib.SymbolMap(None).symbol(999, "brk/b"), "BRK.B")     # no ticker file at all


class Parsing(unittest.TestCase):
    def test_only_p_and_s_of_form_4_are_kept(self):
        fx = Fixture()
        fx.filing("a-1", "05-MAR-2020", [(7, "Jane Roe", "Director,Officer", "CEO")])
        fx.trade("a-1", "P", "03-MAR-2020", 1000, 12.5)
        fx.trade("a-1", "P", "03-MAR-2020", 500, 13.0)          # same day: summed
        fx.trade("a-1", "P", "04-MAR-2020", 100, 14.0)
        fx.trade("a-1", "A", "03-MAR-2020", 9999, 0)            # grant
        fx.trade("a-1", "M", "03-MAR-2020", 9999, 5.0)          # option exercise
        fx.trade("a-1", "F", "03-MAR-2020", 50, 12.5)           # tax withholding
        fx.filing("a-2", "06-MAR-2020", [(8, "John Doe", "Officer", "CFO")])
        fx.trade("a-2", "S", "05-MAR-2020", 200, 20.0)
        fx.filing("a-3", "06-MAR-2020", [(9, "Award Only", "Director", "")])
        fx.trade("a-3", "A", "05-MAR-2020", 200, 0)
        fx.filing("a-5", "06-MAR-2020", [(7, "Jane Roe", "Officer", "CEO")], form="5")
        fx.trade("a-5", "P", "01-JAN-2020", 10, 10.0)           # Form 5: not used
        fx.filing("a-0", "06-MAR-2020", [(7, "Jane Roe", "Officer", "CEO")], form="3")
        filings, st = fx.parse()
        self.assertEqual([f.accession for f in filings], ["a-1", "a-2"])
        a1, a2 = filings
        self.assertEqual([(t.code, t.trans_date, t.shares, t.value, t.n) for t in a1.trades],
                         [("P", date(2020, 3, 3), 1500.0, 1000 * 12.5 + 500 * 13.0, 2),
                          ("P", date(2020, 3, 4), 100.0, 1400.0, 1)])
        self.assertEqual(a1.dollars("P"), 20400.0)
        self.assertEqual(a1.dollars("S"), 0.0)
        self.assertEqual((a1.filing_date, a1.issuer_cik, a1.symbol_raw, a1.title), (date(2020, 3, 5), 1111, "ACME", "CEO"))
        self.assertTrue(a1.is_director and a1.is_officer and a1.is_od and not a1.ten_pct_only)
        self.assertEqual(a2.dollars("S"), 4000.0)
        self.assertEqual(st["not_form4"], 1)
        self.assertEqual(st["lines_P"], 3)
        self.assertEqual(st["lines_S"], 1)

    def test_bad_rows_are_dropped(self):
        fx = Fixture().filing("b-1", "05-MAR-2020", [(7, "Jane Roe", "Director", "")])
        fx.trade("b-1", "P", "03-MAR-2020", 100, 0)                      # price 0
        fx.trade("b-1", "P", "03-MAR-2020", 100, -5)
        fx.trade("b-1", "P", "03-MAR-2020", 100, "")                     # no price
        fx.trade("b-1", "P", "03-MAR-2020", 0, 10)
        fx.trade("b-1", "P", "03-MAR-2020", 10, 5_000_000)               # absurd price
        fx.trade("b-1", "P", "03-MAR-2020", 500_000_000, 50)             # $25bn line
        fx.trade("b-1", "P", "03-MAR-2020", 100, 10, ad="D")             # "purchase" that disposes
        fx.trade("b-1", "P", "09-MAR-2020", 100, 10)                     # traded after it was filed
        fx.trade("b-1", "P", "03-MAR-2020", 100, 10)                     # the one good line
        filings, st = fx.parse()
        self.assertEqual(len(filings), 1)
        self.assertEqual(filings[0].dollars("P"), 1000.0)
        self.assertEqual(st["bad_price_or_shares"], 4)
        self.assertEqual(st["bad_absurd_value"], 2)
        self.assertEqual(st["bad_acquired_disposed"], 1)
        self.assertEqual(st["bad_trade_after_filing"], 1)

    def test_ten_percent_only_filers_are_flagged_and_excluded(self):
        fx = Fixture()
        fx.buy("f-1", "05-MAR-2020", 50, rel="TenPercentOwner", shares=1_000_000, price=10)
        fx.buy("f-2", "05-MAR-2020", 51, rel="Director,TenPercentOwner")
        fx.buy("f-3", "05-MAR-2020", 52, rel="Other")
        by = {f.accession: f for f in fx.parse()[0]}
        self.assertTrue(by["f-1"].ten_pct_only)
        self.assertFalse(by["f-2"].ten_pct_only)
        self.assertTrue(by["f-2"].is_ten_pct and by["f-2"].is_od)
        self.assertFalse(by["f-3"].is_od or by["f-3"].ten_pct_only)
        sigs, st = fx.signals()
        self.assertEqual([s.item_id for s in _kind(sigs, "insider_buy")], ["f345:f-2"])
        self.assertEqual(st["buy_filings_10pct_only"], 1)
        self.assertEqual(st["filings_10pct_only"], 1)
        self.assertEqual(st["filings_other_only"], 1)

    def test_joint_filing_takes_any_owners_role(self):
        fx = Fixture().filing("j-1", "05-MAR-2020", [(60, "Big Fund LP", "TenPercentOwner", ""),
                                                      (61, "Its Partner", "Director", "")])
        fx.trade("j-1", "P", "04-MAR-2020", 10, 10)
        f = fx.parse()[0][0]
        self.assertEqual(f.owner_ciks, (60, 61))
        self.assertTrue(f.is_od and f.is_ten_pct and not f.ten_pct_only)

    def test_zip_and_csv_round_trip(self):
        fx = Fixture().buy("z-1", "05-MAR-2020", 7, traded="03-MAR-2020", shares=300, price=1.25,
                           rel="Officer", title='SVP, "Ops"', symbol="NYSE: ACME")
        fx.filing("z-2", "09-MAR-2020", [(7, "Owner 7", "Officer", "")], form="4/A", orig="05-MAR-2020")
        fx.trade("z-2", "S", "", 5, 2.0)                                 # no transaction date
        s, o, t = fx.tables()
        with tempfile.TemporaryDirectory() as d:
            zpath = Path(d) / "2020q1_form345.zip"
            with zipfile.ZipFile(zpath, "w") as z:
                z.writestr("SUBMISSION.tsv", s)
                z.writestr("REPORTINGOWNER.tsv", o)
                z.writestr("NONDERIV_TRANS.tsv", t)
                z.writestr("FOOTNOTES.tsv", "not read\n")
            filings, _ = ib.parse_zip(zpath)
            out = ib.quarter_file(d, (2020, 1))
            ib.write_filings(out, filings)
            self.assertEqual(ib.kept_quarters(d), [(2020, 1)])
            self.assertEqual(ib.read_filings(out), filings)
        self.assertEqual([f.accession for f in filings], ["z-1", "z-2"])
        self.assertEqual((filings[1].form, filings[1].orig_date), ("4/A", date(2020, 3, 5)))
        self.assertIsNone(filings[1].trades[0].trans_date)


class Availability(unittest.TestCase):
    def test_ts_is_filing_date_2200_never_the_transaction_date(self):
        fx = Fixture().buy("t-1", "05-MAR-2020", 7, traded="20-FEB-2020", shares=100, price=10)
        sigs, _ = fx.signals()
        self.assertTrue(sigs)
        for s in sigs:
            self.assertEqual(s.ts, datetime(2020, 3, 5, 22, 0))
        buy = _kind(sigs, "insider_buy")[0]
        self.assertEqual(buy.value, 1000.0)
        self.assertEqual((buy.meta["first_trade"], buy.meta["filing_date"]), ("2020-02-20", "2020-03-05"))

    def test_store_serves_nothing_before_2200_on_the_filing_date(self):
        fx = Fixture().buy("t-1", "05-MAR-2020", 7, traded="20-FEB-2020")
        store = SignalStore()
        self.assertEqual(ib.write_signals(store, fx.signals()[0]), 2)        # buy + net
        early = store.query("ACME", "insider_buy", datetime(2020, 1, 1), datetime(2020, 3, 5, 21, 59))
        self.assertEqual(early, [])
        got = store.query("ACME", "insider_buy", datetime(2020, 1, 1), datetime(2020, 3, 5, 22, 0))
        self.assertEqual([(ts, v) for ts, v, _ in got], [(datetime(2020, 3, 5, 22, 0), 1000.0)])
        row = store.db.execute("SELECT ts, model, prompt_version FROM signals WHERE kind='insider_buy'").fetchone()
        self.assertEqual(row, ("2020-03-05T22:00:00.000000", "sec-bulk", "v1"))
        ib.write_signals(store, fx.signals()[0])                            # idempotent
        self.assertEqual(store.count()[1], 2)

    def test_emit_from_keeps_warmup_filings_out_of_the_output(self):
        fx = Fixture()
        fx.buy("w-1", "20-MAR-2020", 1).buy("w-2", "25-MAR-2020", 2).buy("w-3", "02-APR-2020", 3)
        sigs, _ = fx.signals(emit_from=date(2020, 4, 1))
        self.assertEqual({s.ts for s in sigs}, {datetime(2020, 4, 2, 22, 0)})
        self.assertEqual(_kind(sigs, "insider_cluster")[0].value, 3.0)        # March still counted


class Amendments(unittest.TestCase):
    def test_restating_amendment_is_dropped(self):
        fx = Fixture().buy("m-1", "05-MAR-2020", 7, traded="03-MAR-2020", shares=100, price=10)
        fx.filing("m-2", "12-MAR-2020", [(7, "Owner 7", "Director", "")], form="4/A", orig="05-MAR-2020")
        fx.trade("m-2", "P", "03-MAR-2020", 100, 10)
        sigs, st = fx.signals()
        self.assertEqual([s.item_id for s in _kind(sigs, "insider_buy")], ["f345:m-1"])
        self.assertEqual(_kind(sigs, "insider_net")[-1].meta["buy"], 1000.0)   # not counted twice
        self.assertEqual(st["amendments_dropped"], 1)

    def test_amendment_correcting_the_trade_date_does_not_double_count(self):
        fx = Fixture().buy("m-1", "05-MAR-2020", 7, traded="03-MAR-2020")
        fx.filing("m-2", "12-MAR-2020", [(7, "Owner 7", "Director", "")], form="4/A", orig="05-MAR-2020")
        fx.trade("m-2", "P", "02-MAR-2020", 100, 10)            # same purchase, date fixed
        sigs, _ = fx.signals()
        self.assertEqual([s.item_id for s in _kind(sigs, "insider_buy")], ["f345:m-1"])

    def test_new_information_in_an_amendment_is_available_when_the_amendment_is_filed(self):
        fx = Fixture().filing("m-1", "05-MAR-2020", [(7, "Owner 7", "Director", "")])
        fx.trade("m-1", "S", "03-MAR-2020", 10, 10)             # original reported only a sale
        fx.filing("m-2", "12-MAR-2020", [(7, "Owner 7", "Director", "")], form="4/A", orig="05-MAR-2020")
        fx.trade("m-2", "S", "03-MAR-2020", 10, 10)             # restated
        fx.trade("m-2", "P", "04-MAR-2020", 50, 10)             # left out of the original
        sigs, st = fx.signals()
        buys = _kind(sigs, "insider_buy")
        self.assertEqual([(s.item_id, s.ts, s.value) for s in buys],
                         [("f345:m-2", datetime(2020, 3, 12, 22, 0), 500.0)])   # not 5 March
        self.assertEqual(buys[0].meta["form"], "4/A")
        self.assertEqual(_kind(sigs, "insider_net")[-1].meta, {"buy": 500.0, "sell": 100.0, "n_filings": 2,
                                                                 "issuer_cik": 1111})
        self.assertEqual((st["amendments_kept"], st["amendment_groups_dropped"]), (1, 1))

    def test_amendment_of_an_original_outside_the_data_is_dropped(self):
        fx = Fixture().filing("m-2", "04-JAN-2020", [(7, "Owner 7", "Director", "")], form="4/A", orig="20-DEC-2019")
        fx.trade("m-2", "P", "18-DEC-2019", 50, 10)
        self.assertEqual(fx.signals(data_start=date(2020, 1, 1))[0], [])
        self.assertEqual(len(_kind(fx.signals()[0], "insider_buy")), 1)        # unknown start: kept


class Cluster(unittest.TestCase):
    def test_third_distinct_buyer_within_30_days_fires(self):
        fx = Fixture()
        fx.buy("c-1", "02-MAR-2020", 1, shares=100, price=10)
        fx.buy("c-2", "10-MAR-2020", 2, shares=200, price=10)
        fx.buy("c-3", "20-MAR-2020", 3, traded="01-MAR-2020", shares=300, price=10)
        cl = _kind(fx.signals()[0], "insider_cluster")
        self.assertEqual(len(cl), 1)
        c = cl[0]
        self.assertEqual((c.ts, c.value, c.symbol), (datetime(2020, 3, 20, 22, 0), 3.0, "ACME"))
        self.assertEqual((c.meta["n_buyers"], c.meta["total_dollars"], c.meta["accessions"]), (3, 6000.0, ["c-3"]))

    def test_same_person_three_times_is_not_a_cluster(self):
        fx = Fixture()
        fx.buy("c-1", "02-MAR-2020", 1).buy("c-2", "10-MAR-2020", 1).buy("c-3", "20-MAR-2020", 1)
        fx.buy("c-4", "21-MAR-2020", 2)
        self.assertEqual(_kind(fx.signals()[0], "insider_cluster"), [])

    def test_only_the_trailing_30_days_count(self):
        fx = Fixture()
        fx.buy("c-1", "01-MAR-2020", 1).buy("c-2", "10-MAR-2020", 2)
        fx.buy("c-3", "01-APR-2020", 3)          # 31 days after c-1: only buyers 2 and 3 in the window
        self.assertEqual(_kind(fx.signals()[0], "insider_cluster"), [])
        fx.buy("c-4", "09-APR-2020", 4)          # exactly 30 days after c-2: buyers 2, 3, 4
        cl = _kind(fx.signals()[0], "insider_cluster")
        self.assertEqual([(c.ts, c.value) for c in cl], [(datetime(2020, 4, 9, 22, 0), 3.0)])
        self.assertEqual(cl[0].meta["window_start"], "2020-03-10")

    def test_later_filings_are_never_counted(self):
        fx = Fixture()
        fx.buy("c-1", "02-MAR-2020", 1).buy("c-2", "03-MAR-2020", 2)
        fx.buy("c-3", "04-MAR-2020", 3).buy("c-4", "05-MAR-2020", 4)
        cl = _kind(fx.signals()[0], "insider_cluster")
        self.assertEqual([(c.ts.day, c.value) for c in cl], [(4, 3.0), (5, 4.0)])    # the 4th counts only on the 5th

    def test_repeat_buys_by_known_buyers_do_not_fire_again(self):
        fx = Fixture()
        fx.buy("c-1", "02-MAR-2020", 1).buy("c-2", "02-MAR-2020", 2).buy("c-3", "02-MAR-2020", 3)
        fx.buy("c-4", "06-MAR-2020", 1)
        cl = _kind(fx.signals()[0], "insider_cluster")
        self.assertEqual([(c.ts, c.value) for c in cl], [(datetime(2020, 3, 2, 22, 0), 3.0)])   # one event for the day
        self.assertEqual(cl[0].item_id, "f345c:1111:20200302")

    def test_ten_percent_holders_and_other_issuers_do_not_count(self):
        fx = Fixture()
        fx.buy("c-1", "02-MAR-2020", 1).buy("c-2", "03-MAR-2020", 2)
        fx.buy("c-3", "04-MAR-2020", 3, rel="TenPercentOwner")
        fx.buy("c-4", "04-MAR-2020", 4, cik=2222, symbol="OTHR")
        self.assertEqual(_kind(fx.signals()[0], "insider_cluster"), [])

    def test_joint_filers_are_one_buyer(self):
        self.assertEqual(ib.distinct_buyers([(1,), (2,), (1, 2), (3,)]), 2)
        self.assertEqual(ib.distinct_buyers([(1,), (2,), (3,)]), 3)
        fx = Fixture().buy("c-1", "02-MAR-2020", 1).buy("c-2", "03-MAR-2020", 2)
        fx.filing("c-3", "04-MAR-2020", [(2, "Owner 2", "Director", ""), (9, "Owner 2 Trust", "Director", "")])
        fx.trade("c-3", "P", "04-MAR-2020", 10, 10)
        self.assertEqual(_kind(fx.signals()[0], "insider_cluster"), [])


class Net(unittest.TestCase):
    def test_ratio(self):
        fx = Fixture()
        fx.buy("n-1", "02-MAR-2020", 1, shares=300, price=10)                     # buy $3,000
        fx.filing("n-2", "10-MAR-2020", [(2, "Owner 2", "Officer", "CFO")])
        fx.trade("n-2", "S", "09-MAR-2020", 100, 10)                              # sell $1,000
        fx.filing("n-3", "10-MAR-2020", [(3, "Fund", "TenPercentOwner", "")])
        fx.trade("n-3", "S", "09-MAR-2020", 1_000_000, 10)                        # fund: ignored
        fx.filing("n-4", "20-MAR-2020", [(4, "Owner 4", "Director", "")])
        fx.trade("n-4", "S", "19-MAR-2020", 500, 10)                              # sell $5,000
        net = _kind(fx.signals()[0], "insider_net")
        self.assertEqual([n.ts for n in net], [datetime(2020, 3, d, 22, 0) for d in (2, 10, 20)])
        self.assertEqual(net[0].value, 1.0)
        self.assertAlmostEqual(net[1].value, (3000 - 1000) / 4000)
        self.assertAlmostEqual(net[2].value, (3000 - 6000) / 9000)
        self.assertEqual(net[2].meta, {"buy": 3000.0, "sell": 6000.0, "n_filings": 3, "issuer_cik": 1111})
        self.assertEqual(net[2].item_id, "f345n:1111:20200320")

    def test_window_is_90_days_of_filing_dates(self):
        fx = Fixture()
        fx.buy("n-1", "01-JAN-2020", 1, shares=100, price=10)
        fx.filing("n-2", "31-MAR-2020", [(2, "Owner 2", "Officer", "")])          # 90 days later: buy still in
        fx.trade("n-2", "S", "30-MAR-2020", 100, 10)
        fx.filing("n-3", "01-APR-2020", [(2, "Owner 2", "Officer", "")])          # 91 days later: buy gone
        fx.trade("n-3", "S", "31-MAR-2020", 100, 10)
        net = _kind(fx.signals()[0], "insider_net")
        self.assertEqual([round(n.value, 6) for n in net], [1.0, 0.0, -1.0])
        self.assertEqual(net[2].meta["buy"], 0.0)

    def test_same_day_filings_make_one_signal(self):
        fx = Fixture().buy("n-1", "02-MAR-2020", 1, shares=100, price=10)
        fx.filing("n-2", "02-MAR-2020", [(2, "Owner 2", "Officer", "")])
        fx.trade("n-2", "S", "28-FEB-2020", 300, 10)
        net = _kind(fx.signals()[0], "insider_net")
        self.assertEqual(len(net), 1)
        self.assertAlmostEqual(net[0].value, -0.5)


class Mapping(unittest.TestCase):
    def test_signals_use_the_cik_ticker_and_skip_unmappable_issuers(self):
        symbols = ib.SymbolMap(parse_tickers({
            "0": {"cik_str": 1111, "ticker": "ACME-B", "title": "Acme"},
            "1": {"cik_str": 4444, "ticker": "GONE", "title": "Someone else now"}}, None))
        fx = Fixture()
        fx.buy("s-1", "02-MAR-2020", 1, symbol="OLDA")                    # CIK known: ACME.B
        fx.buy("s-2", "02-MAR-2020", 2, cik=3333, symbol="GONE")          # recycled ticker: dropped
        fx.buy("s-3", "02-MAR-2020", 3, cik=5555, symbol="(dlst)")        # delisted, ticker free
        sigs, st = fx.signals(symbols)
        self.assertEqual(sorted((s.symbol, s.item_id) for s in _kind(sigs, "insider_buy")),
                         [("ACME.B", "f345:s-1"), ("DLST", "f345:s-3")])
        self.assertEqual(st["insider_buy_unmapped"], 1)
        self.assertEqual(st["insider_buy_mapped_by_cik"], 1)
        self.assertEqual(st["insider_buy_mapped_by_reported"], 1)


if __name__ == "__main__":
    unittest.main()
