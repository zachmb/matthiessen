"""EDGAR pipeline tests. Fixtures are trimmed copies of real response shapes; nothing here
touches the network (the client gets a fake `http`)."""
import argparse
import gzip
import io
import json
import os
import statistics
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from datetime import date, datetime, timedelta
from pathlib import Path
from unittest import mock

from mtc.commands import edgar as edgar_cmd
from mtc.edgar import (EdgarCacheMiss, EdgarClient, EdgarError, EdgarNotFound, RateLimiter,
                       add_cluster_flags, align_announcements, compact_cache, compute_sue,
                       compute_surge, detect_splits, earnings_events, filings, insider_buys,
                       match_announcements, parse_form4, quarterly_eps, quarterly_revenue,
                       revenue_events, to_et, write_insider_buys, write_revenue, write_sue)
from mtc.edgar import client as client_mod
from mtc.edgar import tickers as tickers_mod
from mtc.edgar.earnings import Quarter, eps_facts
from mtc.edgar.insiders import InsiderBuy, purchases
from mtc.edgar.revenue import RevQuarter
from mtc.signals import SignalStore

Q_ENDS = {1: ("01-01", "03-31"), 2: ("04-01", "06-30"), 3: ("07-01", "09-30"), 4: ("10-01", "12-31")}
Q_FILED = {1: "{y}-05-05", 2: "{y}-08-05", 3: "{y}-11-05", 4: "{y1}-02-20"}


def fact(start, end, val, filed, accn=None, form="10-Q"):
    return {"start": start, "end": end, "val": val, "accn": accn or f"acc-{filed}", "fy": int(end[:4]),
            "fp": "Q1", "form": form, "filed": filed}


def qfact(y, q, val, filed=None, **kw):
    s, e = Q_ENDS[q]
    return fact(f"{y}-{s}", f"{y}-{e}", val, filed or Q_FILED[q].format(y=y, y1=y + 1), **kw)


def fyfact(y, val, filed=None, **kw):
    return fact(f"{y}-01-01", f"{y}-12-31", val, filed or f"{y + 1}-02-20", form="10-K", **kw)


def facts_json(rows, tag="EarningsPerShareDiluted", extra=None):
    gaap = {tag: {"label": "EPS", "description": "", "units": {"USD/shares": rows}}}
    gaap.update(extra or {})
    return {"cik": 1, "entityName": "Test Co", "facts": {"us-gaap": gaap}}


def series(eps_by_quarter, y0=2015):
    """eps list -> quarterly facts, with Q4 reported only inside the FY number (as 10-Ks do)."""
    rows = []
    for i in range(0, len(eps_by_quarter), 4):
        y, year = y0 + i // 4, eps_by_quarter[i:i + 4]
        rows += [qfact(y, q + 1, v) for q, v in enumerate(year[:3])]
        if len(year) == 4:
            rows.append(fyfact(y, round(sum(year), 4)))
    return rows


def sub_json(rows, files=()):
    """rows: (accession, form, filingDate, acceptanceDateTime, items, primaryDocument)."""
    cols = list(zip(*rows)) if rows else [[]] * 6
    return {"cik": "1", "name": "Test Co", "tickers": ["TEST"], "filings": {
        "recent": {"accessionNumber": list(cols[0]), "form": list(cols[1]), "filingDate": list(cols[2]),
                   "reportDate": list(cols[2]), "acceptanceDateTime": list(cols[3]),
                   "items": list(cols[4]), "primaryDocument": list(cols[5])},
        "files": list(files)}}


def filing(acc, form, accepted, items=""):
    return {"accession": acc, "form": form, "filing_date": accepted.date().isoformat(), "report_date": "",
            "accepted": accepted, "items": [i for i in items.split(",") if i], "primary_doc": ""}


class FakeHttp:
    def __init__(self, routes):
        self.routes, self.calls, self.headers = dict(routes), [], []
        self.lock = threading.Lock()

    def __call__(self, url, headers):
        with self.lock:
            self.calls.append(url)
            self.headers.append(headers)
        r = self.routes.get(url)
        if r is None:
            return 404, b"not found"
        if isinstance(r, list):                       # a scripted sequence of responses
            r = r.pop(0) if len(r) > 1 else r[0]
        if isinstance(r, tuple):
            return r
        return 200, r if isinstance(r, bytes) else (r if isinstance(r, str) else json.dumps(r)).encode()


def client(routes, tmp, **kw):
    http = FakeHttp(routes)
    kw.setdefault("sleep", lambda s: None)
    return EdgarClient(Path(tmp) / "cache", http=http, **kw), http


FORM4 = """<?xml version="1.0"?>
<ownershipDocument>
  <documentType>4</documentType>
  <issuer><issuerCik>0000000001</issuerCik><issuerName>Test Co</issuerName>
    <issuerTradingSymbol>TEST</issuerTradingSymbol></issuer>
  <reportingOwner>
    <reportingOwnerId><rptOwnerCik>00009{n}</rptOwnerCik><rptOwnerName>{name}</rptOwnerName></reportingOwnerId>
    <reportingOwnerRelationship><isDirector>{director}</isDirector><isOfficer>{officer}</isOfficer>
      <isTenPercentOwner>false</isTenPercentOwner><officerTitle>{title}</officerTitle></reportingOwnerRelationship>
  </reportingOwner>
  <nonDerivativeTable>{txs}</nonDerivativeTable>
  <derivativeTable><derivativeTransaction><transactionCoding><transactionCode>P</transactionCode>
    </transactionCoding></derivativeTransaction></derivativeTable>
</ownershipDocument>"""
TX = """<nonDerivativeTransaction><securityTitle><value>Common Stock</value></securityTitle>
  <transactionDate><value>{d}</value></transactionDate>
  <transactionCoding><transactionFormType>4</transactionFormType><transactionCode>{code}</transactionCode></transactionCoding>
  <transactionAmounts><transactionShares><value>{sh}</value></transactionShares>
    <transactionPricePerShare><value>{px}</value><footnoteId id="F1"/></transactionPricePerShare>
    <transactionAcquiredDisposedCode><value>{ad}</value></transactionAcquiredDisposedCode></transactionAmounts>
  <ownershipNature><directOrIndirectOwnership><value>D</value></directOrIndirectOwnership></ownershipNature>
</nonDerivativeTransaction>"""


def form4(name="Doe Jane", n=1, txs=(("P", 1000, 12.5, "A"),), officer="true", director="0", title="CEO"):
    body = "".join(TX.format(d="2024-03-04", code=c, sh=sh, px=px, ad=ad) for c, sh, px, ad in txs)
    return FORM4.format(name=name, n=n, officer=officer, director=director, title=title, txs=body)


class TimeTest(unittest.TestCase):
    def test_acceptance_is_utc_and_becomes_naive_eastern(self):
        # real AAPL 8-Ks: the filing index page shows 16:30:33 and 16:30:28 Eastern for these
        self.assertEqual(to_et("2026-01-29T21:30:33.000Z"), datetime(2026, 1, 29, 16, 30, 33))   # EST, -5
        self.assertEqual(to_et("2026-07-30T20:30:28.000Z"), datetime(2026, 7, 30, 16, 30, 28))   # EDT, -4
        self.assertIsNone(to_et("2026-01-29T21:30:33.000Z").tzinfo)

    def test_evening_utc_rolls_back_to_the_eastern_date(self):
        self.assertEqual(to_et("2024-03-06T01:15:00.000Z"), datetime(2024, 3, 5, 20, 15))

    def test_zoneless_strings_are_already_eastern(self):
        self.assertEqual(to_et("2026-01-29 16:30:33"), datetime(2026, 1, 29, 16, 30, 33))
        self.assertEqual(to_et("20260129163033"), datetime(2026, 1, 29, 16, 30, 33))


class ClientTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_rate_limiter_spaces_requests(self):
        now, slept = [0.0], []

        def sleep(s):
            slept.append(s)
            now[0] += s
        rl = RateLimiter(8, clock=lambda: now[0], sleep=sleep)
        starts = []
        for _ in range(17):
            rl.acquire()
            starts.append(now[0])
        self.assertAlmostEqual(starts[-1], 2.0)                    # 16 gaps of 1/8 s
        self.assertTrue(all(b - a >= 0.125 - 1e-9 for a, b in zip(starts, starts[1:])))
        self.assertLessEqual(max(sum(1 for s in starts if t <= s < t + 1) for t in starts), 8)

    def test_rate_limiter_is_shared_across_threads(self):
        slots = []
        rl = RateLimiter(10, clock=lambda: 0.0, sleep=lambda s: slots.append(s))   # frozen clock
        ts = [threading.Thread(target=lambda: [rl.acquire() for _ in range(5)]) for _ in range(4)]
        [t.start() for t in ts]
        [t.join() for t in ts]
        got = sorted(round(s, 6) for s in slots)
        self.assertEqual(got, [round(i * 0.1, 6) for i in range(1, 20)])   # 20 distinct slots, 0.1 s apart

    def test_cache_hit_avoids_fetch(self):
        c, http = client({"https://x.test/a.json": {"v": 1}}, self.tmp)
        self.assertEqual(c.get_json("https://x.test/a.json"), {"v": 1})
        self.assertEqual(c.get_json("https://x.test/a.json"), {"v": 1})
        self.assertEqual((len(http.calls), c.requests, c.cache_hits), (1, 1, 1))
        c2, http2 = client({}, self.tmp)                             # a new process: still cached
        self.assertEqual(c2.get_json("https://x.test/a.json"), {"v": 1})
        self.assertEqual(http2.calls, [])

    def test_max_age_refetches_stale_entries(self):
        c, http = client({"https://x.test/a.json": {"v": 1}}, self.tmp)
        c.get_json("https://x.test/a.json", max_age=3600)
        c.get_json("https://x.test/a.json", max_age=3600)
        self.assertEqual(len(http.calls), 1)
        c.get_json("https://x.test/a.json", max_age=-1)             # anything is too old
        self.assertEqual(len(http.calls), 2)
        c.get_json("https://x.test/a.json")                         # immutable: any age is fine
        self.assertEqual(len(http.calls), 2)

    def test_gzip_and_user_agent(self):
        c, http = client({"https://x.test/z": gzip.compress(b'{"z": 2}')}, self.tmp, user_agent="lab x@y.org")
        self.assertEqual(c.get_json("https://x.test/z"), {"z": 2})
        self.assertEqual(http.headers[0]["User-Agent"], "lab x@y.org")
        self.assertIn("gzip", http.headers[0]["Accept-Encoding"])
        with mock.patch.dict("os.environ", {"MTC_SEC_USER_AGENT": "env-agent a@b.org"}):
            self.assertEqual(EdgarClient(self.tmp).user_agent, "env-agent a@b.org")
        with mock.patch.dict("os.environ", clear=True):
            self.assertEqual(EdgarClient(self.tmp).user_agent, "mtc-research admin@example.org")

    # ---- compressed cache, legacy entries, cache-only, compaction ------------------------
    URL = "https://x.test/a.json"

    def entry(self, c, url=None):
        """(compressed path, legacy uncompressed path) of a cache entry."""
        gz = c._path(url or self.URL)
        return gz, gz.with_suffix("")

    def legacy(self, c, body=b'{"v": "legacy"}', url=None):
        gz, raw = self.entry(c, url)
        raw.parent.mkdir(parents=True, exist_ok=True)
        raw.write_bytes(body)
        return gz, raw

    def test_entries_are_written_gzipped(self):
        c, http = client({self.URL: {"v": 1, "pad": "x" * 5000}}, self.tmp)
        c.get_json(self.URL)
        gz, raw = self.entry(c)
        self.assertEqual(gz.suffix, ".gz")
        self.assertFalse(raw.exists())
        self.assertLess(gz.stat().st_size, 500)
        self.assertEqual(json.loads(gzip.decompress(gz.read_bytes()))["v"], 1)
        self.assertEqual([p.name for p in gz.parent.iterdir()], [gz.name])      # no temp file left

    def test_legacy_uncompressed_entry_is_read_without_fetching(self):
        c, http = client({}, self.tmp)
        self.legacy(c)
        self.assertEqual(c.get_json(self.URL), {"v": "legacy"})
        self.assertEqual((http.calls, c.cache_hits), ([], 1))

    def test_legacy_entry_respects_max_age_and_is_dropped_on_refetch(self):
        c, http = client({self.URL: {"v": "new"}}, self.tmp)
        gz, raw = self.legacy(c)
        self.assertEqual(c.get_json(self.URL, max_age=3600), {"v": "legacy"})
        self.assertEqual(c.get_json(self.URL, max_age=-1), {"v": "new"})         # too old: refetched
        self.assertTrue(gz.exists())
        self.assertFalse(raw.exists())                                           # the stale copy is gone

    def test_truncated_gz_falls_back_to_the_complete_original(self):
        # an interrupted compaction can leave a partial .gz next to the original
        c, http = client({}, self.tmp)
        gz, raw = self.legacy(c, b'{"v": "original", "pad": "' + b"y" * 4000 + b'"}')
        gz.write_bytes(gzip.compress(raw.read_bytes())[:40])
        self.assertEqual(c.get_json(self.URL)["v"], "original")
        gz.write_bytes(b"\x1f\x8b garbage that is not a gzip stream")
        self.assertEqual(c.get_json(self.URL)["v"], "original")
        self.assertEqual(http.calls, [])

    def test_complete_gz_wins_over_a_leftover_original(self):
        c, http = client({}, self.tmp)
        gz, raw = self.legacy(c, b'{"v": "leftover"}')
        gz.write_bytes(gzip.compress(b'{"v": "compressed"}'))
        self.assertEqual(c.get_json(self.URL), {"v": "compressed"})

    def test_cache_only_serves_any_age_and_never_fetches(self):
        c, http = client({self.URL: {"v": 1}, "https://x.test/b": {"v": 2}}, self.tmp)
        c.get_json(self.URL)
        off = EdgarClient(Path(self.tmp) / "cache", http=http, cache_only=True)
        self.assertEqual(off.get_json(self.URL, max_age=-1), {"v": 1})           # stale is still served
        with self.assertRaises(EdgarCacheMiss) as cm:
            off.get_json("https://x.test/b")
        self.assertEqual(cm.exception.url, "https://x.test/b")
        self.assertIsInstance(cm.exception, EdgarError)
        self.assertEqual((len(http.calls), off.requests), (1, 0))                # only the first client's fetch

    def test_compact_converts_legacy_entries_and_keeps_content_and_age(self):
        c, http = client({}, self.tmp)
        body = json.dumps({"rows": list(range(3000))}).encode()
        gz, raw = self.legacy(c, body)
        gz2, raw2 = self.legacy(c, b'{"b": 2}', "https://y.test/b.json")
        os.utime(raw, (1_600_000_000, 1_600_000_000))
        c.get_json("https://y.test/b.json")                                      # readable before
        notes = raw.parent / "README.txt"                                        # not a cache entry
        notes.write_text("hands off")
        st = compact_cache(c.cache_dir)
        self.assertEqual((st["entries"], st["converted"], st["errors"]), (2, 2, 0))
        self.assertEqual(st["bytes_before"], len(body) + 8)
        self.assertEqual(st["bytes_after"], gz.stat().st_size + gz2.stat().st_size)
        self.assertLess(st["bytes_after"], st["bytes_before"])
        self.assertFalse(raw.exists() or raw2.exists())
        self.assertEqual(gzip.decompress(gz.read_bytes()), body)
        self.assertEqual(gz.stat().st_mtime, 1_600_000_000)                      # cache age survives
        self.assertEqual(notes.read_text(), "hands off")
        self.assertEqual(sorted(p.name for p in gz.parent.iterdir()), sorted([gz.name, notes.name]))
        self.assertEqual(c.get_json(self.URL), {"rows": list(range(3000))})
        self.assertEqual(http.calls, [])
        again = compact_cache(c.cache_dir)                                       # nothing left to do
        self.assertEqual((again["converted"], again["unchanged"]), (0, 2))
        self.assertEqual(again["bytes_before"], again["bytes_after"])

    def test_compact_interrupted_at_any_point_loses_nothing(self):
        body = json.dumps({"rows": list(range(3000))}).encode()
        real_replace, real_fsync = os.replace, os.fsync

        def die(*a, **k):
            raise KeyboardInterrupt

        for label, patch in (("while writing the .gz", mock.patch.object(client_mod.os, "fsync", die)),
                             ("before the rename", mock.patch.object(client_mod.os, "replace", die)),
                             ("after the rename, before deleting the original",
                              mock.patch.object(Path, "unlink", die))):
            with self.subTest(label), tempfile.TemporaryDirectory() as tmp:
                c, http = client({}, tmp)
                gz, raw = self.legacy(c, body)
                with patch, self.assertRaises(KeyboardInterrupt):
                    compact_cache(c.cache_dir)
                self.assertEqual(raw.read_bytes(), body)                         # original untouched
                self.assertEqual(c.get(self.URL), body)                          # entry still readable
                st = compact_cache(c.cache_dir)                                  # the re-run finishes
                self.assertEqual(st["errors"], 0)
                self.assertEqual(st["converted"] + st["duplicates"], 1)
                self.assertFalse(raw.exists())
                self.assertEqual([p.name for p in gz.parent.iterdir()], [gz.name])
                self.assertEqual(c.get(self.URL), body)
                self.assertEqual(http.calls, [])
        self.assertIs(os.replace, real_replace)
        self.assertIs(os.fsync, real_fsync)

    def test_compact_rebuilds_a_partial_gz_and_keeps_a_complete_one(self):
        c, http = client({}, self.tmp)
        body = b'{"v": "original", "pad": "' + b"z" * 4000 + b'"}'
        gz, raw = self.legacy(c, body)
        gz.write_bytes(gzip.compress(body)[:30])                                 # partial: original wins
        gz2, raw2 = self.legacy(c, b'{"v": "leftover"}', "https://x.test/b.json")
        gz2.write_bytes(gzip.compress(b'{"v": "compressed"}'))                   # complete: .gz wins
        st = compact_cache(c.cache_dir)
        self.assertEqual((st["converted"], st["duplicates"], st["errors"]), (1, 1, 0))
        self.assertEqual(c.get(self.URL), body)
        self.assertEqual(c.get_json("https://x.test/b.json"), {"v": "compressed"})
        self.assertFalse(raw.exists() or raw2.exists())

    def test_compact_recompress_shrinks_old_gz_and_skips_corrupt_ones(self):
        c, http = client({}, self.tmp)
        body = json.dumps({"rows": [{"end": f"2020-{i % 12 + 1:02d}-28", "val": i * 37} for i in range(4000)]}).encode()
        gz, _ = self.entry(c)
        gz.parent.mkdir(parents=True)
        gz.write_bytes(gzip.compress(body, 1))
        os.utime(gz, (1_600_000_000, 1_600_000_000))
        bad, _ = self.entry(c, "https://x.test/bad.json")
        bad.write_bytes(b"\x1f\x8b not gzip")
        tmp_old = gz.with_name(gz.name + ".1.2.tmp")
        tmp_old.write_bytes(b"half")
        os.utime(tmp_old, (1_600_000_000, 1_600_000_000))
        tmp_new = gz.with_name(gz.name + ".3.4.tmp")                             # maybe a live writer's
        tmp_new.write_bytes(b"half")
        before = gz.stat().st_size
        st = compact_cache(c.cache_dir)                                          # default: .gz left alone
        self.assertEqual((st["recompressed"], gz.stat().st_size), (0, before))
        st = compact_cache(c.cache_dir, recompress=True)
        self.assertEqual((st["recompressed"], st["errors"], st["tmp_removed"]), (1, 1, 0))
        self.assertLess(gz.stat().st_size, before)
        self.assertEqual(st["bytes_before"] - st["bytes_after"], before - gz.stat().st_size)
        self.assertEqual(gz.stat().st_mtime, 1_600_000_000)
        self.assertEqual(c.get(self.URL), body)
        self.assertTrue(bad.exists() and tmp_new.exists())
        self.assertFalse(tmp_old.exists())

    def test_cli_compact_reports_bytes(self):
        c, http = client({}, self.tmp)
        gz, raw = self.legacy(c, json.dumps({"rows": list(range(3000))}).encode())
        size = raw.stat().st_size
        a = argparse.ArgumentParser()
        edgar_cmd.register(a.add_subparsers(), Path(self.tmp))
        args = a.parse_args(["edgar-compact", "--cache", str(c.cache_dir)])
        out = io.StringIO()
        with redirect_stdout(out):
            args.fn(args)
        self.assertIn("1 entries: 1 converted to .gz", out.getvalue())
        self.assertIn(f"bytes before {size:,}", out.getvalue())
        self.assertIn(f"after {gz.stat().st_size:,}", out.getvalue())

    def test_retries_429_and_5xx_then_gives_up(self):
        naps = []
        c, http = client({"https://x.test/r": [(429, b"slow down"), (503, b""), (200, b'{"ok": 1}')]},
                         self.tmp, sleep=naps.append, backoff=1.0)
        self.assertEqual(c.get_json("https://x.test/r"), {"ok": 1})
        self.assertEqual(len(http.calls), 3)
        self.assertEqual([n for n in naps if n >= 1], [1.0, 2.0])   # backoff doubles
        c, http = client({"https://x.test/down": (500, b"boom")}, self.tmp, retries=2)
        with self.assertRaises(EdgarError):
            c.get("https://x.test/down")
        self.assertEqual(len(http.calls), 3)

    def test_404_and_403_are_not_retried(self):
        c, http = client({"https://x.test/no": (403, b"Request Rate Threshold Exceeded")}, self.tmp)
        with self.assertRaises(EdgarNotFound):
            c.get("https://x.test/missing")
        with self.assertRaises(EdgarError):
            c.get("https://x.test/no")
        self.assertEqual(len(http.calls), 2)

    def test_filings_pages_back_only_as_far_as_needed(self):
        old = sub_json([("old-1", "8-K", "2010-02-01", "2010-02-01T21:05:00.000Z", "2.02,9.01", "a.htm")])
        sub = sub_json([("new-1", "10-Q", "2024-05-02", "2024-05-02T20:10:00.000Z", "", "q.htm"),
                        ("new-0", "8-K", "2024-05-01", "2024-05-01T20:05:00.000Z", "2.02,9.01", "k.htm")],
                       files=[{"name": "CIK0000000001-submissions-001.json", "filingFrom": "2009-01-01",
                               "filingTo": "2010-12-31"}])
        routes = {"https://data.sec.gov/submissions/CIK0000000001.json": sub,
                  "https://data.sec.gov/submissions/CIK0000000001-submissions-001.json": old["filings"]["recent"]}
        c, http = client(routes, self.tmp)
        rows = filings(c, 1, date(2020, 1, 1))
        self.assertEqual([r["accession"] for r in rows], ["new-0", "new-1"])          # oldest first
        self.assertEqual(rows[0]["accepted"], datetime(2024, 5, 1, 16, 5))
        self.assertEqual(rows[0]["items"], ["2.02", "9.01"])
        self.assertEqual(len(http.calls), 1)
        self.assertEqual([r["accession"] for r in filings(c, 1, None)], ["old-1", "new-0", "new-1"])
        self.assertEqual(len(http.calls), 2)


class TickersTest(unittest.TestCase):
    def test_map_and_exchange_filter(self):
        tm = tickers_mod.parse(
            {"0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
             "1": {"cik_str": 1067983, "ticker": "BRK-B", "title": "BERKSHIRE HATHAWAY INC"},
             "2": {"cik_str": 99, "ticker": "ONLY", "title": "Only In First File"}},
            {"fields": ["cik", "name", "ticker", "exchange"],
             "data": [[320193, "Apple Inc.", "AAPL", "Nasdaq"], [1067983, "BERKSHIRE", "BRK-B", "NYSE"],
                      [5, "Pink Co", "PINK", "OTC"], [6, "No Exchange", "NOEX", None]]})
        self.assertEqual(tm.cik("aapl"), 320193)
        self.assertEqual(tm.cik("BRK.B"), 1067983)
        self.assertEqual(tm.cik("ONLY"), 99)
        self.assertEqual(sorted(c.ticker for c in tm.listed()), ["AAPL", "BRK-B"])
        with self.assertRaises(KeyError):
            tm.cik("GONE")


class EpsTest(unittest.TestCase):
    def test_q4_is_fy_minus_three_quarters(self):
        qs, _ = quarterly_eps(facts_json(series([1.00, 1.10, 1.20, 1.50])))
        self.assertEqual([q.period_end for q in qs], [date(2015, 3, 31), date(2015, 6, 30),
                                                      date(2015, 9, 30), date(2015, 12, 31)])
        q4 = qs[-1]
        self.assertAlmostEqual(q4.eps, 1.50)
        self.assertTrue(q4.derived)
        self.assertEqual((q4.filed, q4.form), (date(2016, 2, 20), "10-K"))
        self.assertFalse(any(q.derived for q in qs[:3]))

    def test_q4_not_derived_when_a_quarter_is_missing(self):
        rows = [r for r in series([1.00, 1.10, 1.20, 1.50]) if r["end"] != "2015-06-30"]
        qs, _ = quarterly_eps(facts_json(rows))
        self.assertEqual([q.period_end for q in qs], [date(2015, 3, 31), date(2015, 9, 30)])

    def test_reported_q4_is_used_as_is(self):
        rows = series([1.00, 1.10, 1.20, 1.50]) + [qfact(2015, 4, 1.47, form="10-K")]   # same 10-K
        q4 = quarterly_eps(facts_json(rows))[0][-1]
        self.assertEqual((q4.eps, q4.derived), (1.47, False))

    def test_ytd_and_other_durations_are_ignored(self):
        rows = series([1.00, 1.10, 1.20]) + [fact("2015-01-01", "2015-06-30", 2.10, "2015-08-05"),
                                             fact("2015-01-01", "2015-09-30", 3.30, "2015-11-05")]
        self.assertEqual([q.eps for q in quarterly_eps(facts_json(rows))[0]], [1.00, 1.10, 1.20])

    def test_first_filed_value_wins_over_restatement(self):
        rows = series([1.00, 1.10, 1.20, 1.50, 1.05, 1.15])
        rows.append(qfact(2015, 1, 0.80, filed="2016-05-05"))        # restated as a comparative a year on
        rows.append(qfact(2015, 2, 0.85, filed="2016-08-05"))
        qs, splits = quarterly_eps(facts_json(rows))
        q1 = qs[0]
        self.assertEqual((q1.eps, q1.filed, q1.accession), (1.00, date(2015, 5, 5), "acc-2015-05-05"))
        self.assertEqual(qs[1].eps, 1.10)
        self.assertEqual(splits, [])                                 # a 20% restatement is not a split
        self.assertAlmostEqual(qs[3].eps, 1.50)                      # derived Q4 unaffected too

    def test_period_seen_only_as_comparative_is_history_not_an_event(self):
        rows = series([1.00, 1.10, 1.20, 1.50], y0=2016) + [qfact(2015, 1, 0.90, filed="2016-05-05")]
        qs, _ = quarterly_eps(facts_json(rows))
        self.assertTrue(qs[0].backfilled)
        match_announcements(qs, [])
        self.assertIsNone(qs[0].announced)
        self.assertIsNotNone(qs[1].announced)

    def test_basic_eps_fallback_per_period(self):
        basic = {"EarningsPerShareBasic": {"units": {"USD/shares": [qfact(2015, 1, 1.02), qfact(2015, 2, 1.12)]}}}
        qs, _ = quarterly_eps(facts_json([qfact(2015, 1, 1.00)], extra=basic))
        self.assertEqual([(q.eps, q.tag) for q in qs], [(1.00, "EarningsPerShareDiluted"),
                                                        (1.12, "EarningsPerShareBasic")])

    def test_tag_that_reported_the_period_first_wins(self):
        # loss quarter tagged "basic and diluted" originally, re-tagged diluted a year later
        both = {"EarningsPerShareBasicAndDiluted": {"units": {"USD/shares": [qfact(2015, 1, -0.30)]}}}
        qs, _ = quarterly_eps(facts_json([qfact(2015, 1, -0.31, filed="2016-05-05")], extra=both))
        self.assertEqual((qs[0].eps, qs[0].filed, qs[0].backfilled), (-0.30, date(2015, 5, 5), False))

    def test_split_is_detected_and_history_rescaled(self):
        eps = [2.00, 2.20, 2.40, 2.60, 2.20, 2.40, 2.60, 2.80, 2.50]
        rows = series(eps[:8]) + [qfact(2017, 1, 1.25),               # first quarter after a 2:1 split
                                  qfact(2016, 1, 1.10, filed="2017-05-05")]   # comparative, restated /2
        qs, splits = quarterly_eps(facts_json(rows))
        self.assertEqual(splits, [(date(2017, 5, 5), 2)])
        self.assertEqual(qs[4].eps, 2.20)                            # stored value stays as first filed
        match_announcements(qs, [])
        ev = compute_sue("T", 1, qs, splits)[-1]
        self.assertAlmostEqual(ev.eps_lag4, 1.10)
        self.assertAlmostEqual(ev.ue, 0.15)                          # not 1.25 - 2.20
        before = compute_sue("T", 1, qs, splits)[-2]                 # pre-split quarter: untouched basis
        self.assertAlmostEqual(before.ue, 0.20)

    def test_late_split_does_not_produce_phantom_inverse(self):
        # 2:1 split takes effect after Q2 2016. The Q3 2016 10-Q has no comparatives, so the split
        # is only seen in the Q1 2017 10-Q. The Q3 2017 10-Q re-reports Q3 2016 unchanged (it was
        # already post-split): that must not read as a 1:2 reverse split.
        rows = series([2.00, 2.20, 2.40, 2.60]) + [
            fact("2016-01-01", "2016-03-31", 1.00, "2016-05-05"),
            fact("2016-04-01", "2016-06-30", 1.10, "2016-08-05"),
            fact("2016-07-01", "2016-09-30", 0.60, "2016-11-05"),          # post-split, no comparative
            fact("2017-01-01", "2017-03-31", 0.55, "2017-05-05"),
            fact("2016-01-01", "2016-03-31", 0.50, "2017-05-05"),          # comparative restated /2
            fact("2017-07-01", "2017-09-30", 0.65, "2017-11-05"),
            fact("2016-07-01", "2016-09-30", 0.60, "2017-11-05")]          # comparative, unchanged
        qs, splits = quarterly_eps(facts_json(rows))
        self.assertEqual(splits, [(date(2016, 11, 5), 2)])
        match_announcements(qs, [])
        ev = [e for e in compute_sue("T", 1, qs, splits) if e.period_end == date(2017, 9, 30)][0]
        self.assertAlmostEqual(ev.eps_lag4, 0.60)
        self.assertAlmostEqual(ev.ue, 0.05)

    def test_split_adjusts_derived_q4(self):
        rows = [qfact(2015, 1, 2.00), qfact(2015, 2, 2.00), qfact(2015, 3, 1.00),       # Q3 already post-split
                fact("2015-04-01", "2015-06-30", 1.00, "2015-11-05"),
                fact("2015-01-01", "2015-06-30", 2.00, "2015-08-05"),
                fact("2015-01-01", "2015-06-30", 1.00, "2015-11-05"),
                fyfact(2015, 4.10)]
        qs, splits = quarterly_eps(facts_json(rows))
        self.assertEqual(splits, [(date(2015, 11, 5), 2)])
        self.assertAlmostEqual(qs[-1].eps, 4.10 - (1.00 + 1.00 + 1.00))

    def test_eps_facts_skips_instant_and_malformed_rows(self):
        rows = [qfact(2015, 1, 1.0), {"end": "2015-03-31", "val": 9, "filed": "2015-05-05"},
                {"start": "2015-01-01", "end": "2015-03-31", "val": None, "filed": "2015-05-05"}]
        self.assertEqual(len(eps_facts(facts_json(rows))), 1)
        self.assertEqual(eps_facts({"facts": {}}), [])


class AnnouncementTest(unittest.TestCase):
    def q(self, accession="acc-2024-05-05"):
        return Quarter(date(2024, 3, 31), 1.0, date(2024, 5, 5), accession, "10-Q", "EarningsPerShareDiluted")

    def test_press_release_8k_is_the_announcement(self):
        fl = [filing("k1", "8-K", datetime(2024, 4, 25, 16, 5), "2.02,9.01"),
              filing("acc-2024-05-05", "10-Q", datetime(2024, 5, 5, 8, 0)),
              filing("k0", "8-K", datetime(2024, 4, 10, 9, 0), "5.02"),             # not earnings
              filing("ka", "8-K/A", datetime(2024, 4, 20, 9, 0), "2.02")]          # amendment: ignored
        q = match_announcements([self.q()], fl)[0]
        self.assertEqual((q.announced, q.source, q.announce_accession), (datetime(2024, 4, 25, 16, 5), "8-K", "k1"))

    def test_falls_back_to_report_acceptance_time(self):
        fl = [filing("acc-2024-05-05", "10-Q", datetime(2024, 5, 5, 17, 12)),
              filing("late", "8-K", datetime(2024, 5, 9, 16, 5), "2.02"),            # after the 10-Q
              filing("prev", "8-K", datetime(2024, 3, 20, 16, 5), "2.02")]           # before period end
        q = match_announcements([self.q()], fl)[0]
        self.assertEqual((q.announced, q.source), (datetime(2024, 5, 5, 17, 12), "10-Q"))

    def test_unknown_report_uses_filing_date_1730(self):
        q = match_announcements([self.q()], [])[0]
        self.assertEqual((q.announced, q.source), (datetime(2024, 5, 5, 17, 30), "filed_date"))

    def test_8k_outside_100_days_is_not_used(self):
        q = Quarter(date(2024, 3, 31), 1.0, date(2024, 8, 1), "r", "10-Q", "t")       # very late report
        fl = [filing("k", "8-K", datetime(2024, 7, 20, 16, 5), "2.02"), filing("r", "10-Q", datetime(2024, 8, 1, 9, 0))]
        self.assertEqual(match_announcements([q], fl)[0].source, "10-Q")

    def test_preannouncement_takes_the_last_release_by_default(self):
        fl = [filing("pre", "8-K", datetime(2024, 4, 8, 7, 0), "2.02,7.01"),         # preliminary numbers
              filing("real", "8-K", datetime(2024, 4, 25, 16, 5), "2.02,9.01"),
              filing("acc-2024-05-05", "10-Q", datetime(2024, 5, 5, 8, 0))]
        q = match_announcements([self.q()], fl)[0]
        self.assertEqual((q.announced, q.n_releases), (datetime(2024, 4, 25, 16, 5), 2))
        q = match_announcements([self.q()], fl, pick="first")[0]
        self.assertEqual(q.announced, datetime(2024, 4, 8, 7, 0))

    def test_a_late_release_for_the_previous_quarter_is_not_reused(self):
        q1 = Quarter(date(2023, 12, 31), 1.0, date(2024, 4, 3), "r1", "10-K", "t")
        q2 = Quarter(date(2024, 3, 31), 1.0, date(2024, 5, 10), "r2", "10-Q", "t")
        fl = [filing("k1", "8-K", datetime(2024, 4, 2, 16, 5), "2.02"),              # Q4 results, after Q1 ended
              filing("r1", "10-K", datetime(2024, 4, 3, 16, 0)), filing("r2", "10-Q", datetime(2024, 5, 10, 16, 0))]
        match_announcements([q1, q2], fl)
        self.assertEqual((q1.source, q1.announced), ("8-K", datetime(2024, 4, 2, 16, 5)))
        self.assertEqual((q2.source, q2.announced), ("10-Q", datetime(2024, 5, 10, 16, 0)))

    def test_report_accepted_before_the_8k_caps_the_time(self):
        fl = [filing("acc-2024-05-05", "10-Q", datetime(2024, 5, 5, 6, 30)), filing("k", "8-K", datetime(2024, 5, 5, 7, 0), "2.02")]
        self.assertEqual(match_announcements([self.q()], fl)[0].announced, datetime(2024, 5, 5, 6, 30))


class SueTest(unittest.TestCase):
    EPS = [1.00, 1.10, 1.20, 1.30,
           1.10, 1.25, 1.15, 1.50,
           1.30, 1.20, 1.45, 1.60]

    def events(self, eps):
        qs, splits = quarterly_eps(facts_json(series(eps)))
        match_announcements(qs, [])
        return compute_sue("TEST", 1, qs, splits)

    def test_needs_four_prior_unexpected_earnings(self):
        ev = self.events(self.EPS)
        self.assertEqual(len(ev), 12)
        self.assertTrue(all(e.ue is None and e.sue is None for e in ev[:4]))          # no year-ago quarter
        self.assertEqual([e.n_hist for e in ev[4:9]], [0, 1, 2, 3, 4])
        self.assertTrue(all(e.sue is None for e in ev[4:8]))                         # UE known, too little history
        self.assertAlmostEqual(ev[5].ue, 0.15)
        self.assertIsNotNone(ev[8].sue)

    def test_value_matches_hand_calculation(self):
        ev = self.events(self.EPS)
        ue = [0.10, 0.15, -0.05, 0.20]                                               # 2016 vs 2015
        self.assertAlmostEqual(ev[8].sue, (1.30 - 1.10) / statistics.stdev(ue))
        self.assertAlmostEqual(ev[8].eps_lag4, 1.10)
        ue.append(0.20)
        self.assertAlmostEqual(ev[9].sue, (1.20 - 1.25) / statistics.stdev(ue))
        self.assertEqual(ev[9].n_hist, 5)

    def test_history_window_is_the_previous_eight_quarters(self):
        eps = self.EPS + [1.50, 1.10, 1.70, 1.90, 1.00]                               # through 2019 Q1
        ev = self.events(eps)
        last = ev[-1]
        ues = [eps[i] - eps[i - 4] for i in range(4, 16)]                             # UEs before the last quarter
        self.assertEqual(last.n_hist, 8)
        self.assertAlmostEqual(last.sue, (eps[16] - eps[12]) / statistics.stdev(ues[-8:]))

    def test_uses_only_the_past(self):
        base = self.events(self.EPS)
        changed = self.EPS[:10] + [9.99, -5.0]                                        # alter the last two quarters
        again = self.events(changed)
        self.assertEqual([e.sue for e in base[:10]], [e.sue for e in again[:10]])
        self.assertNotEqual(base[10].sue, again[10].sue)

    def test_later_restatement_does_not_change_sue(self):
        rows = series(self.EPS)
        base = quarterly_eps(facts_json(rows))
        rows2 = rows + [qfact(2016, 1, 0.70, filed="2017-05-05"),                     # 2017 Q1 10-Q restates 2016 Q1
                        qfact(2016, 2, 0.75, filed="2017-08-05")]
        out = []
        for qs, splits in (base, quarterly_eps(facts_json(rows2))):
            match_announcements(qs, [])
            out.append([(e.eps, e.eps_lag4, e.sue) for e in compute_sue("T", 1, qs, splits)])
        self.assertEqual(out[0], out[1])

    def test_fact_filed_after_the_quarter_is_not_in_its_history(self):
        rows = [r for r in series(self.EPS) if r["end"] != "2015-03-31"]
        rows.append(qfact(2015, 1, 1.00, filed="2019-01-10"))                         # surfaces years later
        qs, splits = quarterly_eps(facts_json(rows))
        match_announcements(qs, [])
        ev = {e.period_end: e for e in compute_sue("T", 1, qs, splits)}
        self.assertIsNone(ev[date(2016, 3, 31)].ue)                                  # 2015 Q1 unknown in May 2016
        self.assertNotIn(date(2015, 3, 31), ev)

    def test_flat_history_gives_no_sue(self):
        ev = self.events([1.0, 1.0, 1.0, 1.0, 1.1, 1.1, 1.1, 1.1, 1.3])
        self.assertEqual((ev[-1].n_hist, ev[-1].sue), (4, None))


class PipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        subs = [("acc-2017-05-05", "10-Q", "2017-05-05", "2017-05-05T12:00:00.000Z", "", "q.htm"),
                ("pr-1", "8-K", "2017-04-27", "2017-04-27T20:05:10.000Z", "2.02,9.01", "pr.htm"),
                ("acc-2017-02-20", "10-K", "2017-02-20", "2017-02-20T22:15:00.000Z", "", "k.htm")]
        self.routes = {
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json": facts_json(series(SueTest.EPS[:9])),
            "https://data.sec.gov/submissions/CIK0000000001.json": sub_json(subs),
            "https://www.sec.gov/files/company_tickers.json": {"0": {"cik_str": 1, "ticker": "TEST", "title": "Test Co"}},
            "https://www.sec.gov/files/company_tickers_exchange.json":
                {"fields": ["cik", "name", "ticker", "exchange"], "data": [[1, "Test Co", "TEST", "Nasdaq"]]},
        }

    def test_events_and_signals_carry_availability_time(self):
        c, http = client(self.routes, self.tmp)
        ev = earnings_events(c, "TEST", 1, date(2017, 1, 1))
        self.assertEqual([e.period_end for e in ev], [date(2016, 12, 31), date(2017, 3, 31)])
        q4, q1 = ev
        self.assertEqual((q4.announced, q4.source, q4.derived), (datetime(2017, 2, 20, 17, 15), "10-K", True))
        self.assertEqual((q1.announced, q1.source), (datetime(2017, 4, 27, 16, 5, 10), "8-K"))
        self.assertIsNone(q4.sue)
        store = SignalStore(":memory:")
        self.assertEqual(write_sue(store, ev, latency_minutes=5), 1)
        ts = datetime(2017, 4, 27, 16, 10, 10)
        self.assertEqual(store.query("TEST", "sue", datetime(2017, 1, 1), ts - timedelta(seconds=1)), [])
        (got_ts, value, meta), = store.query("TEST", "sue", datetime(2017, 1, 1), ts)
        self.assertEqual(got_ts, ts)                                  # 16:05:10 ET acceptance + 5 min
        self.assertAlmostEqual(value, q1.sue)
        self.assertEqual({k: meta[k] for k in ("eps", "eps_lag4", "period_end", "source", "form")},
                         {"eps": 1.30, "eps_lag4": 1.10, "period_end": "2017-03-31", "source": "8-K", "form": "10-Q"})
        self.assertEqual(write_sue(store, ev), 1)                     # idempotent: same item id
        self.assertEqual(store.count(), (0, 1))                       # no rows in `items`: nothing for the LLM scorer

    def test_cli_sue_and_show(self):
        http = FakeHttp(self.routes)
        a = argparse.ArgumentParser()
        sub = a.add_subparsers()
        edgar_cmd.register(sub, Path(self.tmp))
        db = str(Path(self.tmp) / "sig.db")
        with mock.patch("mtc.edgar.client.urllib_fetch", http), mock.patch("mtc.edgar.client.time.sleep", lambda s: None):
            args = a.parse_args(["edgar-sue", "--symbols", "test,GONE", "--signals-db", db, "--start", "2015-01-01"])
            args.state = self.tmp
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args)
            self.assertIn("1 signals for 1/2 symbols", out.getvalue())
            self.assertIn("GONE    FAILED", out.getvalue())
            self.assertTrue((Path(self.tmp) / "data" / "edgar").is_dir())          # default cache under root
            args = a.parse_args(["edgar-show", "TEST"])
            args.state = self.tmp
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args)
        self.assertIn("2017-03-31", out.getvalue())
        self.assertIn("2017-04-27 16:05 8-K", out.getvalue())
        self.assertEqual(len(SignalStore(db).query("TEST", "sue", datetime(2017, 1, 1), datetime(2018, 1, 1))), 1)


def rev_json(by_tag, unit="USD", eps_rows=None):
    """{tag: rows} -> companyfacts with revenue facts (and optionally diluted EPS rows)."""
    gaap = {tag: {"label": tag, "description": "", "units": {unit: rows}} for tag, rows in by_tag.items()}
    if eps_rows is not None:
        gaap["EarningsPerShareDiluted"] = {"label": "EPS", "description": "", "units": {"USD/shares": eps_rows}}
    return {"cik": 1, "entityName": "Test Co", "facts": {"us-gaap": gaap}}


CONTRACT = "RevenueFromContractWithCustomerExcludingAssessedTax"


class RevenueTest(unittest.TestCase):
    def quarters(self, by_tag, **kw):
        return {q.period_end.isoformat(): q for q in quarterly_revenue(rev_json(by_tag, **kw))}

    def test_q4_is_fy_minus_three_quarters(self):
        q = self.quarters({"Revenues": series([100e6, 110e6, 120e6, 170e6])})
        self.assertEqual(list(q), ["2015-03-31", "2015-06-30", "2015-09-30", "2015-12-31"])
        q4 = q["2015-12-31"]
        self.assertEqual((q4.revenue, q4.derived, q4.q4_method, q4.form), (170e6, True, "3q", "10-K"))
        self.assertEqual((q4.filed, q4.tag), (date(2016, 2, 20), "Revenues"))
        self.assertEqual((q["2015-06-30"].revenue, q["2015-06-30"].derived), (110e6, False))

    def test_q4_from_nine_month_figure_when_a_quarter_is_missing(self):
        rows = [qfact(2015, 1, 100e6), qfact(2015, 3, 120e6),
                fact("2015-01-01", "2015-06-30", 210e6, "2015-08-05"),            # 6M: not a quarter, not 9M
                fact("2015-01-01", "2015-09-30", 330e6, "2015-11-05"), fyfact(2015, 500e6)]
        q = self.quarters({"Revenues": rows})
        self.assertEqual(list(q), ["2015-03-31", "2015-09-30", "2015-12-31"])     # YTD facts are not quarters
        self.assertEqual((q["2015-12-31"].revenue, q["2015-12-31"].q4_method), (170e6, "9m"))

    def test_q4_not_derived_without_nine_months_on_file(self):
        rows = [qfact(2015, 1, 100e6), qfact(2015, 3, 120e6), fyfact(2015, 500e6)]
        self.assertEqual(list(self.quarters({"Revenues": rows})), ["2015-03-31", "2015-09-30"])
        late = [qfact(2015, 1, 100e6), qfact(2015, 2, 110e6), qfact(2015, 3, 120e6, filed="2016-05-05"),
                fyfact(2015, 500e6)]                                              # Q3 filed after the 10-K
        self.assertNotIn("2015-12-31", self.quarters({"Revenues": late}))

    def test_reported_q4_is_used_as_is(self):
        rows = series([100e6, 110e6, 120e6, 170e6]) + [qfact(2015, 4, 171e6, filed="2016-02-20", form="10-K")]
        q4 = self.quarters({"Revenues": rows})["2015-12-31"]
        self.assertEqual((q4.revenue, q4.derived, q4.q4_method), (171e6, False, ""))

    def test_long_fourth_quarter_is_derived(self):
        # 12-12-12-16 week fiscal year (COST): Q4 is 112 days, too long to be a "quarter" fact
        rows = [fact("2014-09-01", "2014-11-23", 27e9, "2014-12-17"), fact("2014-11-24", "2015-02-15", 27e9, "2015-03-11"),
                fact("2015-02-16", "2015-05-10", 26e9, "2015-06-03"),
                fact("2014-09-01", "2015-08-30", 116e9, "2015-10-14", form="10-K")]
        q4 = self.quarters({"Revenues": rows})["2015-08-30"]
        self.assertEqual((q4.revenue, q4.derived), (36e9, True))

    def test_first_filed_value_wins_over_restatement(self):
        rows = series([100e6, 110e6, 120e6, 170e6]) + [
            qfact(2015, 1, 90e6, filed="2016-05-05", accn="restated"),            # comparative in next year's 10-Q
            qfact(2016, 1, 130e6)]
        q = self.quarters({"Revenues": rows})
        self.assertEqual((q["2015-03-31"].revenue, q["2015-03-31"].filed), (100e6, date(2015, 5, 5)))
        self.assertEqual(q["2015-12-31"].revenue, 170e6)                          # Q4 still from first-filed parts

    def test_tag_fallback_is_per_period(self):
        q = self.quarters({"SalesRevenueNet": [qfact(2016, 1, 100e6), qfact(2016, 2, 110e6)],
                           CONTRACT: [qfact(2016, 3, 120e6)],
                           "RevenuesNetOfInterestExpense": [qfact(2017, 1, 130e6)]})
        self.assertEqual([(k, v.tag, v.revenue) for k, v in q.items()],
                         [("2016-03-31", "SalesRevenueNet", 100e6), ("2016-06-30", "SalesRevenueNet", 110e6),
                          ("2016-09-30", CONTRACT, 120e6), ("2017-03-31", "RevenuesNetOfInterestExpense", 130e6)])

    def test_tag_that_reported_the_period_first_wins(self):
        # filed under the old tag first, re-reported a year later under the new one (restated)
        q = self.quarters({CONTRACT: [qfact(2017, 1, 95e6, filed="2018-05-05")],
                           "SalesRevenueNet": [qfact(2017, 1, 100e6)]})
        self.assertEqual((q["2017-03-31"].tag, q["2017-03-31"].revenue), ("SalesRevenueNet", 100e6))

    def test_same_filing_tie_goes_to_the_earlier_tag_in_the_list(self):
        q = self.quarters({CONTRACT: [qfact(2019, 1, 80e6)], "Revenues": [qfact(2019, 1, 100e6)],
                           "SalesRevenueGoodsNet": [qfact(2019, 1, 60e6)]})
        self.assertEqual((q["2019-03-31"].tag, q["2019-03-31"].revenue), ("Revenues", 100e6))

    def test_q4_uses_one_tag_for_the_year_and_its_quarters(self):
        # total revenues and a contract-revenue subset side by side: never subtract one from the other
        total, part = [100e6, 110e6, 120e6, 170e6], [80e6, 85e6, 90e6, 95e6]
        q = self.quarters({CONTRACT: series(part), "Revenues": series(total)})
        self.assertEqual((q["2015-12-31"].revenue, q["2015-12-31"].tag, q["2015-12-31"].q4_method),
                         (170e6, "Revenues", "3q"))
        # the year is only tagged as contract revenue: its own quarters are used, not the totals
        q = self.quarters({CONTRACT: series(part), "Revenues": series(total)[:3]})
        self.assertEqual((q["2015-12-31"].revenue, q["2015-12-31"].tag, q["2015-09-30"].tag),
                         (95e6, CONTRACT, "Revenues"))

    def test_q4_across_a_tag_change_is_flagged(self):
        q = self.quarters({"SalesRevenueNet": series([100e6, 110e6, 120e6]), "Revenues": [fyfact(2015, 500e6)]})
        q4 = q["2015-12-31"]
        self.assertEqual((q4.revenue, q4.tag, q4.q4_method), (170e6, "Revenues", "3q-mixed"))

    def test_negative_derived_q4_is_dropped(self):
        # the 10-K's year excludes a business that the 10-Qs still included
        q = self.quarters({"Revenues": series([100e6, 110e6, 120e6]) + [fyfact(2015, 300e6)]})
        self.assertEqual(list(q), ["2015-03-31", "2015-06-30", "2015-09-30"])

    def test_only_usd_duration_facts_count(self):
        self.assertEqual(self.quarters({"Revenues": series([1e6, 1e6, 1e6, 1e6])}, unit="EUR"), {})
        rows = [{"end": "2015-03-31", "val": 5e6, "filed": "2015-05-05", "accn": "a", "form": "10-Q"},   # instant
                {"start": "2015-01-01", "end": "2015-03-31", "val": None, "filed": "2015-05-05"},
                qfact(2015, 2, 110e6)]
        self.assertEqual(list(self.quarters({"Revenues": rows})), ["2015-06-30"])

    def test_period_seen_only_as_comparative_is_history_not_an_event(self):
        rows = [qfact(2015, 1, 100e6, filed="2016-05-05"), qfact(2016, 1, 130e6)]
        q = quarterly_revenue(rev_json({"Revenues": rows}))
        self.assertEqual([x.backfilled for x in q], [True, False])
        match_announcements(q, [])
        self.assertEqual([x.announced is None for x in q], [True, False])


class SurgeTest(unittest.TestCase):
    #       2015 (base)       2016: yoy +10 +20 +10 +30     2017: +20 +50 ...
    REV = [100, 100, 100, 100, 110, 120, 110, 130, 130, 170, 120, 160]

    def events(self, rev, extra=()):
        q = quarterly_revenue(rev_json({"Revenues": series([v * 1e6 for v in rev]) + list(extra)}))
        match_announcements(q, [])
        return compute_surge("TEST", 1, q)

    def test_needs_four_prior_differences(self):
        ev = self.events(self.REV)
        self.assertEqual([e.period_end for e in ev][:2], [date(2015, 3, 31), date(2015, 6, 30)])
        self.assertTrue(all(e.surge is None for e in ev[:8]))                    # 4 base + 4 differences
        self.assertEqual([e.n_hist for e in ev[4:9]], [0, 1, 2, 3, 4])
        self.assertIsNone(ev[3].ue)                                              # no year-ago quarter yet
        self.assertEqual(ev[7].ue, 30e6)                                         # difference exists, no std yet
        self.assertIsNotNone(ev[8].surge)

    def test_value_matches_hand_calculation(self):
        ev = self.events(self.REV)
        e = ev[8]                                                                # 2017 Q1: 130 vs 110
        self.assertEqual((e.revenue, e.revenue_lag4, e.ue, e.tag_lag4), (130e6, 110e6, 20e6, "Revenues"))
        sd = statistics.stdev([10e6, 20e6, 10e6, 30e6])
        self.assertAlmostEqual(e.ue_std, sd)
        self.assertAlmostEqual(e.surge, 20e6 / sd)
        self.assertAlmostEqual(ev[9].surge, 50e6 / statistics.stdev([10e6, 20e6, 10e6, 30e6, 20e6]))
        self.assertTrue(ev[11].derived)                                          # Q4 = FY - 9M feeds the same math
        self.assertAlmostEqual(ev[11].surge, 30e6 / statistics.stdev([10e6, 20e6, 10e6, 30e6, 20e6, 50e6, 10e6]))

    def test_history_window_is_the_previous_eight_quarters(self):
        rev = [100, 100, 100, 100, 110, 120, 110, 130, 130, 170, 120, 160, 150, 180, 150, 170, 170]
        e = self.events(rev)[-1]                                                 # 2019 Q1
        prev8 = [rev[i] - rev[i - 4] for i in range(8, 16)]
        self.assertEqual(e.n_hist, 8)
        self.assertAlmostEqual(e.surge, (170 - 150) / statistics.stdev(prev8))   # scale-invariant

    def test_growth_surprise_matches_hand_calculation(self):
        ev = self.events(self.REV)
        e = ev[8]
        g = [0.10, 0.20, 0.10, 0.30]                                             # 2016 growth rates
        self.assertAlmostEqual(e.growth, 130 / 110 - 1)
        self.assertAlmostEqual(e.growth_mean, statistics.fmean(g))
        self.assertAlmostEqual(e.growth_surprise, (130 / 110 - 1 - statistics.fmean(g)) / statistics.stdev(g))
        g = [0.20, 0.10, 0.30, 130 / 110 - 1]                                    # the window is 4, not 8
        self.assertAlmostEqual(ev[9].growth_surprise, (170 / 120 - 1 - statistics.fmean(g)) / statistics.stdev(g))
        self.assertTrue(all(x.growth_surprise is None for x in ev[:8]))
        self.assertEqual([x.n_growth for x in ev[4:9]], [0, 1, 2, 3, 4])

    def test_growth_surprise_needs_all_four_and_positive_year_ago_revenue(self):
        rev = list(self.REV)
        rev[4] = 0                                                               # 2016 Q1 revenue of zero
        ev = self.events(rev + [150, 160])
        self.assertAlmostEqual(ev[4].growth, -1.0)                               # 0 vs 100 is a valid rate
        self.assertIsNone(ev[8].growth)                                          # 2017 Q1: year-ago is 0
        self.assertIsNone(ev[8].growth_surprise)
        self.assertIsNotNone(ev[8].surge)                                        # the USD version still works
        for i in (9, 10, 11, 12):                                                # 2017 Q1's rate is in their window
            self.assertEqual((ev[i].n_growth, ev[i].growth_surprise), (3, None))
        self.assertEqual(ev[13].n_growth, 4)                                     # 2018 Q2: four clean rates again
        self.assertIsNotNone(ev[13].growth_surprise)

    def test_uses_only_the_past(self):
        base = self.events(self.REV)
        changed = self.events(self.REV[:10] + [999, 5])
        for a, b in zip(base[:10], changed[:10]):
            self.assertEqual((a.surge, a.growth_surprise, a.ue), (b.surge, b.growth_surprise, b.ue))
        self.assertNotEqual(base[10].surge, changed[10].surge)

    def test_later_restatement_does_not_change_surge(self):
        restated = [qfact(2016, q, 50e6, filed=f"2017-{m}-05", accn=f"r{q}") for q, m in ((1, "05"), (2, "08"))]
        base, again = self.events(self.REV), self.events(self.REV, restated)
        self.assertEqual([e.surge for e in base], [e.surge for e in again])
        self.assertEqual([e.growth_surprise for e in base], [e.growth_surprise for e in again])

    def test_fact_filed_after_the_quarter_is_not_in_its_history(self):
        # 2016 Q1 first appears as a comparative in the 2017 Q1 10-Q, filed after 2016 Q4's report
        rows = series([v * 1e6 for v in self.REV])
        rows = [r for r in rows if not (r["end"] == "2016-03-31" and r["start"] == "2016-01-01")]
        rows.append(qfact(2016, 1, 110e6, filed="2017-05-05"))
        q = quarterly_revenue(rev_json({"Revenues": rows}))
        match_announcements(q, [])
        ev = {e.period_end: e for e in compute_surge("TEST", 1, q)}
        self.assertNotIn(date(2016, 3, 31), ev)                                  # backfilled: no event
        self.assertEqual(ev[date(2016, 9, 30)].n_hist, 1)                        # only 2016 Q2 before it
        self.assertEqual(ev[date(2017, 3, 31)].revenue_lag4, 110e6)              # on file by then: usable

    def test_flat_history_gives_no_surge(self):
        ev = self.events([100, 100, 100, 100, 110, 110, 110, 110, 130])
        self.assertEqual((ev[-1].n_hist, ev[-1].surge, ev[-1].growth_surprise), (4, None, None))
        self.assertAlmostEqual(ev[-1].growth_mean, 0.10)


class RevenuePipelineTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        subs = [("acc-2017-05-05", "10-Q", "2017-05-05", "2017-05-05T12:00:00.000Z", "", "q.htm"),
                ("pr-1", "8-K", "2017-04-27", "2017-04-27T20:05:10.000Z", "2.02,9.01", "pr.htm"),
                ("acc-2017-02-20", "10-K", "2017-02-20", "2017-02-20T22:15:00.000Z", "", "k.htm")]
        facts = rev_json({"SalesRevenueNet": series([v * 1e6 for v in SurgeTest.REV[:9]])},
                         eps_rows=series(SueTest.EPS[:9]))
        self.routes = {
            "https://data.sec.gov/api/xbrl/companyfacts/CIK0000000001.json": facts,
            "https://data.sec.gov/submissions/CIK0000000001.json": sub_json(subs),
            "https://www.sec.gov/files/company_tickers.json":
                {"0": {"cik_str": 1, "ticker": "TEST", "title": "Test Co"},
                 "1": {"cik_str": 2, "ticker": "COLD", "title": "Never Fetched Co"}},
            "https://www.sec.gov/files/company_tickers_exchange.json":
                {"fields": ["cik", "name", "ticker", "exchange"], "data": [[1, "Test Co", "TEST", "Nasdaq"]]},
        }

    def test_surge_and_sue_share_the_announcement_time(self):
        c, http = client(self.routes, self.tmp)
        sue = {e.period_end: e for e in earnings_events(c, "TEST", 1, date(2017, 1, 1))}
        ev = revenue_events(c, "TEST", 1, date(2017, 1, 1))
        self.assertEqual([e.period_end for e in ev], [date(2016, 12, 31), date(2017, 3, 31)])
        for e in ev:
            self.assertEqual((e.announced, e.source), (sue[e.period_end].announced, sue[e.period_end].source))
            self.assertEqual(e.announce_from, "eps")
        self.assertEqual((ev[1].announced, ev[1].source), (datetime(2017, 4, 27, 16, 5, 10), "8-K"))
        store = SignalStore(":memory:")
        write_sue(store, sue.values(), latency_minutes=5)
        self.assertEqual(write_revenue(store, ev, latency_minutes=5), (1, 1))
        ts = datetime(2017, 4, 27, 16, 10, 10)                                   # acceptance + 5 min
        rows = {k: store.query("TEST", k, datetime(2017, 1, 1), ts) for k in ("sue", "surge", "rev_growth_surprise")}
        self.assertEqual([r[0][0] for r in rows.values()], [ts, ts, ts])
        self.assertEqual(store.query("TEST", "surge", datetime(2017, 1, 1), ts - timedelta(seconds=1)), [])
        _, value, meta = rows["surge"][0]
        self.assertAlmostEqual(value, ev[1].surge)
        self.assertEqual({k: meta[k] for k in ("revenue", "revenue_lag4", "tag", "tag_lag4", "period_end", "ue", "n_hist")},
                         {"revenue": 130e6, "revenue_lag4": 110e6, "tag": "SalesRevenueNet",
                          "tag_lag4": "SalesRevenueNet", "period_end": "2017-03-31", "ue": 20e6, "n_hist": 4})
        _, value, meta = rows["rev_growth_surprise"][0]
        self.assertAlmostEqual(value, ev[1].growth_surprise)
        self.assertAlmostEqual(meta["growth"], 130 / 110 - 1, places=6)
        self.assertEqual((meta["n_growth"], meta["tag"]), (4, "SalesRevenueNet"))
        self.assertEqual(write_revenue(store, ev), (1, 1))                       # idempotent
        self.assertEqual(store.count(), (0, 3))

    def test_revenue_without_eps_is_matched_by_the_same_rules(self):
        q = [RevQuarter(date(2017, 3, 31), 130e6, date(2017, 5, 5), "acc-q", "10-Q", "Revenues"),
             RevQuarter(date(2017, 6, 30), 140e6, date(2017, 8, 4), "acc-q2", "10-Q", "Revenues")]
        eps = [Quarter(date(2017, 6, 30), 1.0, date(2017, 8, 4), "acc-q2", "10-Q", "EarningsPerShareDiluted",
                       announced=datetime(2017, 7, 27, 8, 0), source="8-K", announce_accession="pr-2", n_releases=2)]
        fl = [filing("pr-1", "8-K", datetime(2017, 4, 27, 16, 5), "2.02"),
              filing("acc-q", "10-Q", datetime(2017, 5, 5, 8, 0)),
              filing("pr-2a", "8-K", datetime(2017, 7, 20, 16, 5), "2.02"),
              filing("pr-2", "8-K", datetime(2017, 7, 27, 8, 0), "2.02"),
              filing("acc-q2", "10-Q", datetime(2017, 8, 4, 8, 0))]
        align_announcements(q, eps, fl)
        self.assertEqual((q[0].announced, q[0].source, q[0].announce_from),
                         (datetime(2017, 4, 27, 16, 5), "8-K", "revenue"))
        self.assertEqual((q[1].announced, q[1].announce_accession, q[1].n_releases, q[1].announce_from),
                         (datetime(2017, 7, 27, 8, 0), "pr-2", 2, "eps"))
        # revenue first filed after the EPS (an amended report): it keeps its own, later, time
        q = [RevQuarter(date(2017, 6, 30), 140e6, date(2017, 8, 20), "acc-q2a", "10-Q/A", "Revenues")]
        align_announcements(q, eps, fl + [filing("acc-q2a", "10-Q/A", datetime(2017, 8, 20, 9, 0))])
        self.assertEqual((q[0].announce_from, q[0].announced >= eps[0].announced), ("revenue", True))

    def test_cli_revenue_reads_only_the_cache(self):
        c, http = client(self.routes, self.tmp)
        cache = str(c.cache_dir)
        revenue_events(c, "TEST", 1)                                             # warm the cache
        tickers_mod.load(c)
        a = argparse.ArgumentParser()
        edgar_cmd.register(a.add_subparsers(), Path(self.tmp))
        db = str(Path(self.tmp) / "sig.db")

        def no_network(url, headers):
            raise AssertionError(f"network used for {url}")

        with mock.patch("mtc.edgar.client.urllib_fetch", no_network):
            args = a.parse_args(["edgar-revenue", "--symbols", "test,COLD,NOPE", "--signals-db", db,
                                 "--cache", cache, "--workers", "1", "--start", "2015-01-01", "--verbose"])
            args.state = self.tmp
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args)
            text = out.getvalue()
            self.assertIn("9 quarters -> 1 surge + 1 rev_growth_surprise signals for 1/3 symbols", text)
            self.assertIn("1 not in SEC ticker list, 1 not cached, 0 failed", text)
            self.assertIn("COLD    not cached: https://data.sec.gov/api/xbrl/companyfacts/CIK0000000002.json", text)
            self.assertRegex(text, r"SalesRevenueNet\s+1\s+100.0%")
            args = a.parse_args(["edgar-show", "TEST", "--revenue", "--cache-only", "--cache", cache])
            args.state = self.tmp
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args)
            self.assertIn("2017-04-27 16:05 8-K", out.getvalue())
            self.assertIn("Q4=FY-9M(3q)", out.getvalue())
            args = a.parse_args(["edgar-sue", "--symbols", "COLD", "--signals-db", db, "--cache", cache, "--cache-only"])
            args.state = self.tmp
            out = io.StringIO()
            with redirect_stdout(out):
                args.fn(args)
            self.assertIn("COLD    FAILED", out.getvalue())
        store = SignalStore(db)
        self.assertEqual(len(store.query("TEST", "surge", datetime(2017, 1, 1), datetime(2018, 1, 1))), 1)
        self.assertEqual(len(store.query("TEST", "rev_growth_surprise", datetime(2017, 1, 1), datetime(2018, 1, 1))), 1)


class InsiderTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()

    def test_parse_purchase(self):
        p = parse_form4(form4(txs=(("P", 1000, 12.5, "A"), ("P", 500, 13.0, "A"))))
        self.assertEqual((p["issuer_cik"], p["symbol"]), (1, "TEST"))
        self.assertEqual(p["owners"], [{"name": "Doe Jane", "cik": "91", "is_director": False, "is_officer": True,
                                        "is_ten_pct": False, "title": "CEO"}])
        buys = purchases(p)
        self.assertEqual([(t["shares"], t["price"], t["value"], t["date"]) for t in buys],
                         [(1000.0, 12.5, 12500.0, "2024-03-04"), (500.0, 13.0, 6500.0, "2024-03-04")])

    def test_grants_sales_and_derivatives_are_not_purchases(self):
        p = parse_form4(form4(txs=(("A", 5000, 0, "A"), ("S", 300, 14.0, "D"), ("M", 100, 2.0, "A"), ("F", 50, 14.0, "D"))))
        self.assertEqual([t["code"] for t in p["transactions"]], ["A", "S", "M", "F"])   # derivative P not listed
        self.assertEqual(purchases(p), [])

    def fetch(self, rows, docs, **kw):
        routes = {"https://data.sec.gov/submissions/CIK0000000001.json": sub_json(rows)}
        routes.update({f"https://www.sec.gov/Archives/edgar/data/1/{k}": v for k, v in docs.items()})
        c, http = client(routes, self.tmp)
        return insider_buys(c, "TEST", 1, **kw), http

    def test_fetch_buys_and_skip_sales(self):
        rows = [("0001-24-000003", "4", "2024-03-12", "2024-03-12T21:10:00.000Z", "", "xslF345X05/doc3.xml"),
                ("0001-24-000002", "4", "2024-03-07", "2024-03-07T23:40:00.000Z", "", "xslF345X05/doc2.xml"),
                ("0001-24-000001", "4", "2024-03-05", "2024-03-06T01:15:00.000Z", "", ""),
                ("0001-24-000000", "8-K", "2024-03-01", "2024-03-01T21:10:00.000Z", "2.02", "k.htm")]
        docs = {"000124000003/doc3.xml": form4("Roe Rick", 2, (("P", 200, 10.0, "A"),), officer="0", director="1", title=""),
                "000124000002/doc2.xml": form4(txs=(("S", 900, 15.0, "D"),)),
                "000124000001/index.json": {"directory": {"item": [{"name": "0001-24-000001-index.html"},
                                                                   {"name": "primary_doc.xml"}]}},
                "000124000001/primary_doc.xml": form4(txs=(("P", 1000, 12.5, "A"), ("P", 500, 13.0, "A"), ("A", 9, 0, "A")))}
        buys, http = self.fetch(rows, docs)
        self.assertEqual([b.accession for b in buys], ["0001-24-000001", "0001-24-000003"])
        b = buys[0]
        self.assertEqual(b.accepted, datetime(2024, 3, 5, 20, 15))    # 01:15Z is the evening before, Eastern
        self.assertEqual((b.value, b.shares, b.n_trades), (19000.0, 1500.0, 2))
        self.assertAlmostEqual(b.price, 19000 / 1500)
        self.assertTrue(b.is_officer and not b.is_director)
        self.assertEqual((b.cluster, buys[1].cluster, buys[1].n_insiders_30d), (False, True, 2))
        self.assertIn("https://www.sec.gov/Archives/edgar/data/1/000124000003/doc3.xml", http.calls)  # xsl dir dropped
        store = SignalStore(":memory:")
        self.assertEqual(write_insider_buys(store, buys, latency_minutes=5), 2)
        got = store.query("TEST", "insider_buy", datetime(2024, 1, 1), datetime(2024, 3, 5, 20, 19, 59))
        self.assertEqual(got, [])
        (ts, value, meta), = store.query("TEST", "insider_buy", datetime(2024, 1, 1), datetime(2024, 3, 5, 20, 20))
        self.assertEqual((ts, value), (datetime(2024, 3, 5, 20, 20), 19000.0))
        self.assertEqual((meta["owner"], meta["title"], meta["is_officer"], meta["cluster"]), ("Doe Jane", "CEO", True, False))

    def test_date_range_and_cap_limit_requests(self):
        rows = [(f"0001-24-00001{i}", "4", f"2024-0{i}-10", f"2024-0{i}-10T21:00:00.000Z", "", "f.xml") for i in range(1, 7)]
        docs = {f"00012400001{i}/f.xml": form4(n=i, name=f"P{i}") for i in range(1, 7)}
        buys, http = self.fetch(rows, docs, start=date(2024, 2, 1), end=date(2024, 5, 31), max_filings=2)
        self.assertEqual([b.accepted.month for b in buys], [4, 5])    # the most recent two inside the range
        self.assertEqual(len(http.calls), 3)                          # submissions + 2 documents

    def test_filing_about_another_issuer_is_skipped(self):
        rows = [("0001-24-000001", "4", "2024-03-05", "2024-03-05T21:00:00.000Z", "", "f.xml")]
        other = form4().replace("<issuerCik>0000000001", "<issuerCik>0000000777")
        self.assertEqual(self.fetch(rows, {"000124000001/f.xml": other})[0], [])

    def test_cluster_flag_is_point_in_time(self):
        def buy(day, who, sym="TEST"):
            return InsiderBuy(sym, 1, f"a{day}{who}", datetime(2024, 1, 1, 17) + timedelta(days=day), 1e4, 100, 100,
                              [{"name": who, "cik": who, "is_director": True, "is_officer": False,
                                "is_ten_pct": False, "title": ""}])
        buys = add_cluster_flags([buy(0, "A"), buy(10, "A"), buy(25, "B"), buy(50, "A"), buy(70, "C"),
                                  buy(71, "D", "OTHER")])
        self.assertEqual([(b.symbol, b.cluster, b.n_insiders_30d) for b in buys],
                         [("OTHER", False, 1),
                          ("TEST", False, 1),      # first buy: the later ones don't make it a cluster
                          ("TEST", False, 1),      # same person again
                          ("TEST", True, 2),       # B joins within 30 days of A
                          ("TEST", True, 2),       # A, 25 days after B
                          ("TEST", True, 2)])      # C, 20 days after A

    def test_joint_filers_on_one_form_are_one_buyer(self):
        owner = lambda n: {"name": n, "cik": n, "is_director": False, "is_officer": False, "is_ten_pct": True, "title": ""}
        b = InsiderBuy("TEST", 1, "a1", datetime(2024, 1, 2, 17), 1e6, 100, 100, [owner("Fund LP"), owner("Fund GP")])
        self.assertEqual([(x.cluster, x.n_insiders_30d) for x in add_cluster_flags([b])], [(False, 1)])


if __name__ == "__main__":
    unittest.main()



class TestEpsScaleErrors(unittest.TestCase):
    """Sub-annual EPS on a different scale from the annual EPS is dropped (HAL, ICE pattern)."""

    def _facts(self, rows):
        from mtc.edgar.earnings import eps_facts
        cf = {"facts": {"us-gaap": {"EarningsPerShareDiluted": {"units": {"USD/shares": rows}}}}}
        return {(f["start"].isoformat(), f["end"].isoformat()): f["val"] for f in eps_facts(cf)}

    def test_scaled_quarter_is_dropped(self):
        got = self._facts([
            {"start": "2021-04-01", "end": "2021-06-30", "val": 450000.0, "filed": "2021-07-23", "accn": "B", "form": "10-Q"},
            {"start": "2021-07-01", "end": "2021-09-30", "val": 0.27, "filed": "2021-10-22", "accn": "C", "form": "10-Q"},
            {"start": "2021-01-01", "end": "2021-12-31", "val": 1.60, "filed": "2022-02-10", "accn": "D", "form": "10-K"}])
        self.assertNotIn(("2021-04-01", "2021-06-30"), got)
        self.assertEqual(got[("2021-07-01", "2021-09-30")], 0.27)

    def test_large_eps_on_a_large_annual_scale_is_kept(self):
        got = self._facts([
            {"start": "2021-04-01", "end": "2021-06-30", "val": 18000.0, "filed": "2021-08-01", "accn": "B", "form": "10-Q"},
            {"start": "2021-01-01", "end": "2021-12-31", "val": 60000.0, "filed": "2022-02-25", "accn": "D", "form": "10-K"}])
        self.assertEqual(got[("2021-04-01", "2021-06-30")], 18000.0)

    def test_no_annual_figure_keeps_the_value(self):
        got = self._facts([
            {"start": "2021-04-01", "end": "2021-06-30", "val": 450000.0, "filed": "2021-07-23", "accn": "B", "form": "10-Q"}])
        self.assertIn(("2021-04-01", "2021-06-30"), got)
