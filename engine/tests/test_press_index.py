"""Use only the SEC's own document listing when filing headers are missing."""
import unittest

from mtc.edgar import press


def index(name="results.htm", size=4096, kind="EX-99.1"):
    return (f'<table><tr><td>2</td><td>Results</td><td><a href="elsewhere">{name}</a></td>'
            f'<td>{kind}</td><td>{size}</td></tr></table>')


class Fixture:
    def __init__(self, error, size=4096):
        self.error, self.size = error, size
        self.calls = []

    def get_json(self, url):
        return {"directory": {"item": [{"name": "results.htm", "size": str(self.size)}]}}

    def get_text(self, url):
        self.calls.append(url)
        if url.endswith("-headers.html"):
            raise self.error
        return index(size=self.size)


class DocumentIndexTest(unittest.TestCase):
    def test_missing_headers_use_only_the_verified_filename(self):
        for error in (press.EdgarNotFound(404, "url"), press.EdgarCacheMiss("url")):
            client = Fixture(error)
            found = press.find_exhibit(client, 42, "0000000042-14-000001", "filing.htm")
            self.assertEqual(found, ("https://www.sec.gov/Archives/edgar/data/42/"
                                     "000000004214000001/results.htm", "EX-99.1"))
            self.assertEqual(len(client.calls), 2)

    def test_refusal_and_rate_limit_do_not_trigger_another_request(self):
        for status in (403, 429, 500):
            client = Fixture(press.EdgarError(status, "url"))
            with self.assertRaises(press.EdgarError):
                press.find_exhibit(client, 42, "0000000042-14-000001")
            self.assertEqual(len(client.calls), 1)

    def test_reject_unlisted_or_mismatched_names_and_oversize_exhibits(self):
        self.assertFalse(press._index_documents(index(), {}))
        self.assertFalse(press._index_documents(index(), {"results.htm": 100}))
        self.assertFalse(press._index_documents(index("../bad.htm"), {"../bad.htm": 4096}))
        self.assertFalse(press._index_documents(index(kind="EX-10"), {"results.htm": 4096}))
        client = Fixture(press.EdgarNotFound(404, "url"), press.MAX_EXHIBIT_BYTES + 1)
        self.assertIsNone(press.find_exhibit(client, 42, "0000000042-14-000001"))
