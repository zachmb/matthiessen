import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path

from mtc import llm

try:
    import numpy as np
    from mtc.research import alpha_agent as A
    from mtc.research import alpha_dsl as D
    from mtc.research import factors as F
except ImportError:                                   # numpy is an optional research extra
    np = None


def flat(C, V=None):
    """A panel from a close matrix: open = high = low = close."""
    C = np.asarray(C, dtype=float)
    V = np.ones(C.shape) if V is None else np.asarray(V, dtype=float)
    dates = np.arange(np.datetime64("2020-01-01"), np.datetime64("2020-01-01") + len(C))
    return F.Panel(dates, [f"S{j}" for j in range(C.shape[1])], C.copy(), C.copy(), C.copy(), C, V)


def random_panel(T=320, N=24, seed=0, holes=True):
    rng = np.random.default_rng(seed)
    C = 50 * np.exp(np.cumsum(rng.normal(0, 0.02, (T, N)), axis=0))
    O = C * (1 + rng.normal(0, 0.005, (T, N)))
    H, L = np.maximum(O, C) * 1.004, np.minimum(O, C) * 0.996
    V = np.exp(rng.normal(11, 1, (T, N)))
    if holes:                                         # halts and late listings
        for a in (O, H, L, C, V):
            a[:T // 8, 0] = np.nan
            a[T // 3:T // 3 + 3, 1] = np.nan
            a[2 * T // 3, 2:5] = np.nan
    dates = np.arange(np.datetime64("2018-01-01"), np.datetime64("2018-01-01") + T)
    return F.Panel(dates, [f"S{j}" for j in range(N)], O, H, L, C, V)


def planted_panel(T=900, N=60, seed=1, edge=0.004):
    """Random walks, except that today's VOLUME carries a signal for tomorrow's open-to-close
    return. So rank(volume) has real edge and nothing else does."""
    rng = np.random.default_rng(seed)
    sig = rng.normal(size=(T, N))
    r = rng.normal(0, 0.02, size=(T, N))
    gap = rng.normal(0, 0.005, size=(T, N))
    C = np.empty((T, N)); O = np.empty((T, N))
    C[0] = O[0] = 50
    for t in range(1, T):
        O[t] = C[t - 1] * (1 + gap[t])
        C[t] = O[t] * (1 + r[t] + edge * sig[t - 1])
    H, L = np.maximum(O, C) * 1.005, np.minimum(O, C) * 0.995
    V = 1e5 * np.exp(sig)
    dates = np.arange(np.datetime64("2015-01-02"), np.datetime64("2015-01-02") + T)
    return F.Panel(dates, [f"S{j}" for j in range(N)], O, H, L, C, V)


VALID = [
    "close", "-close", "rank(-delta(close, 5))", "-ts_std(returns, 60)",
    "(close - open) / (high - low + 0.001)", "rank(ts_corr(rank(volume), rank(close), 10))",
    "where(returns > 0, volume, -volume)", "clip(zscore(overnight), -3, 3)",
    "ts_rank(dollar_volume, 20) * sign(intraday)", "decay_linear(vwap_proxy / close - 1, 8)",
    "log(ts_mean(volume, 5) + 1) - log(delay(ts_mean(volume, 60), 5) + 1)",
    "abs(ts_zscore(close, 20)) <= 2", "ts_sum(overnight, 5) + ts_max(high, 504) / ts_min(low, 1)",
    "1.5e-3 * close", "close == open", "close != delay(close, 1)",
]

REJECT = {
    "__import__('os')": "not an allowed function",
    "__import__('os').system('rm -rf /')": "",
    "(1).__class__": "Attribute",
    "close.__class__.__mro__": "Attribute",
    "open('x')": "field, not a function",              # open is a FIELD; calling it must fail
    "close(5)": "field, not a function",
    "[x for x in close]": "ListComp",
    "(x for x in close)": "GeneratorExp",
    "{x: 1 for x in close}": "",
    "lambda: close": "Lambda",
    "(lambda x: x)(close)": "",
    "ts_mean(close, 100000)": "out of range",
    "ts_mean(close, 505)": "out of range",
    "ts_mean(close, 0)": "out of range",
    "ts_mean(close, -5)": "literal whole number",
    "ts_mean(close, 5.0)": "literal whole number",
    "ts_mean(close, True)": "literal whole number",
    "ts_mean(close, 2 + 3)": "literal whole number",
    "delay(close, volume)": "literal whole number",
    "'close'": "only numbers",
    "rank('close')": "only numbers",
    "close + 'a'": "only numbers",
    "b'x' + close": "only numbers",
    "close[0]": "Subscript",
    "close[1:]": "Subscript",
    "close ** 2": "Pow",
    "close % 2": "Mod",
    "close // 2": "FloorDiv",
    "close @ open": "MatMult",
    "close << 2": "",
    "~close": "",
    "not close": "",
    "+close": "",
    "close and open": "BoolOp",
    "close if close > 1 else open": "IfExp",
    "1 < close < 2": "single comparison",
    "close is open": "",
    "close in open": "",
    "rank(close, axis=1)": "keyword",
    "rank(*close)": "starred",
    "rank(**close)": "",
    "rank(close, open)": "takes 1 argument",
    "ts_corr(close, 5)": "takes 3 argument",
    "clip(close, open, high)": "literal numbers",
    "clip(close, 3, -3)": "lo must not be above hi",
    "eval('1')": "", "exec('1')": "", "getattr(close, 'x')": "", "print(close)": "",
    "np.log(close)": "", "os": "unknown name", "rank": "is a function", "foo + close": "unknown name",
    "(close := 5)": "", "close; open": "", "import os": "", "x = close": "", "await close": "",
    "f'{close}'": "", "...": "", "None": "", "True + close": "only numbers", "1j * close": "only numbers",
    "1e999 * close": "out of range", "1 + 2": "at least one data field", "": "empty", "   ": "empty",
    "rank(": "cannot parse", "9" * 300 + " * close": "out of range",
    "-" * 40 + "close": "nested too deeply",
    "rank(" * 13 + "close" + ")" * 13: "nested too deeply",
    " + ".join(["close"] * 60): "",                     # too many nodes (and too long)
    "close" + " + 1" * 45: "",
    "(((((%s)))))": "",
    "(" * 300 + "close" + ")" * 300: "",
}


def _balanced(depth):
    return "low" if depth == 0 else f"({_balanced(depth - 1)}+{_balanced(depth - 1)})".replace("low+low", "1+low")


del REJECT["(((((%s)))))"]
REJECT[_balanced(6)] = "too big"                      # short and shallow, but 127 nodes


@unittest.skipIf(np is None, "numpy not installed")
class DslSafetyTest(unittest.TestCase):
    def test_accepts_valid(self):
        p = random_panel(T=80, N=8)
        for f in VALID:
            with self.subTest(f):
                self.assertIsNone(D.validate(f))
                out = D.evaluate(f, p)
                self.assertEqual(out.shape, p.C.shape)
                self.assertFalse(np.isinf(out).any())

    def test_rejects(self):
        for f, why in REJECT.items():
            with self.subTest(f[:50]):
                with self.assertRaises(D.DSLError) as cm:
                    D.parse(f)
                self.assertIn(why, str(cm.exception))
                with self.assertRaises(D.DSLError):
                    D.evaluate(f, None)               # rejected before any data is touched
                with self.assertRaises(D.DSLError):
                    D.canonicalize(f)

    def test_non_string(self):
        for f in (None, 5, b"close", ["close"]):
            with self.assertRaises(D.DSLError):
                D.parse(f)

    def test_nothing_is_executed(self):
        # if anything were eval'd, this would create the file
        with tempfile.TemporaryDirectory() as d:
            target = Path(d) / "pwned"
            for f in (f"open({str(target)!r}, 'w')", f"__import__('pathlib').Path({str(target)!r}).touch()"):
                self.assertIsNotNone(D.validate(f))
            self.assertFalse(target.exists())

    def test_every_function_is_documented_and_reachable(self):
        ref = D.reference()
        for name in D.FUNCS:
            self.assertIn(name + "(", ref)
        for name in D.FIELDS:
            self.assertIn(name, ref)
        self.assertEqual({k.split("(")[0] for k in D.FUNC_DOCS}, set(D.FUNCS))


@unittest.skipIf(np is None, "numpy not installed")
class DslValuesTest(unittest.TestCase):
    def setUp(self):
        self.p = flat([[1, 10], [2, 10], [4, 10], [3, 10], [5, 10], [6, 10]], V=[[1, 6], [2, 5], [3, 4], [4, 3], [5, 2], [6, 1]])

    def col(self, f, j=0, p=None):
        return D.evaluate(f, p or self.p)[:, j].tolist()

    def assertSeq(self, got, want):
        self.assertEqual(len(got), len(want))
        for g, w in zip(got, want):
            if w is None:
                self.assertTrue(g != g, f"expected nan, got {g}")
            else:
                self.assertAlmostEqual(g, w, places=9)

    def test_fields(self):
        p = random_panel(T=30, N=4, holes=False)
        np.testing.assert_allclose(D.evaluate("vwap_proxy", p), (p.H + p.L + p.C) / 3)
        np.testing.assert_allclose(D.evaluate("dollar_volume", p), p.C * p.V)
        np.testing.assert_allclose(D.evaluate("intraday", p), p.C / p.O - 1)
        np.testing.assert_allclose(D.evaluate("overnight", p)[1:], p.O[1:] / p.C[:-1] - 1)
        np.testing.assert_allclose(D.evaluate("returns", p)[1:], p.C[1:] / p.C[:-1] - 1)
        self.assertTrue(np.isnan(D.evaluate("returns", p)[0]).all())
        self.assertTrue(np.isnan(D.evaluate("overnight", p)[0]).all())

    def test_delay_delta(self):
        self.assertSeq(self.col("delay(close, 2)"), [None, None, 1, 2, 4, 3])
        self.assertSeq(self.col("delta(close, 1)"), [None, 1, 2, -1, 2, 1])

    def test_rolling(self):
        self.assertSeq(self.col("ts_sum(close, 3)"), [None, 3, 7, 9, 12, 14])       # 2 of 3 days is enough
        self.assertSeq(self.col("ts_mean(close, 3)"), [None, 1.5, 7 / 3, 3, 4, 14 / 3])
        self.assertSeq(self.col("ts_max(close, 3)"), [None, 2, 4, 4, 5, 6])
        self.assertSeq(self.col("ts_min(close, 3)"), [None, 1, 1, 2, 3, 3])
        self.assertSeq(self.col("ts_std(close, 3)")[2:3], [float(np.std([1, 2, 4]))])
        self.assertSeq(self.col("ts_std(close, 3)", j=1)[2:], [0, 0, 0, 0])         # constant: exactly 0
        self.assertSeq(self.col("ts_zscore(close, 3)", j=1)[2:], [None] * 4)        # 0/0 is nan, not inf
        z = (4 - 7 / 3) / np.std([1, 2, 4])
        self.assertSeq(self.col("ts_zscore(close, 3)")[2:3], [z])

    def test_ts_rank_and_decay(self):
        # window of 3 ending at each day: share of values <= today's
        self.assertSeq(self.col("ts_rank(close, 3)"), [None, 1, 1, 2 / 3, 1, 1])
        self.assertSeq(self.col("decay_linear(close, 3)")[2:4], [(3 * 4 + 2 * 2 + 1 * 1) / 6, (3 * 3 + 2 * 4 + 1 * 2) / 6])

    def test_ts_corr(self):
        self.assertSeq(self.col("ts_corr(close, close * 2 + 1, 4)")[3:], [1, 1, 1])
        self.assertSeq(self.col("ts_corr(close, -close, 4)")[3:], [-1, -1, -1])
        want = float(np.corrcoef([4, 3, 5, 6], [3, 4, 5, 6])[0, 1])
        self.assertSeq(self.col("ts_corr(close, volume, 4)")[5:], [want])
        self.assertSeq(self.col("ts_corr(close, volume, 4)", j=1)[3:], [None] * 3)  # constant side: undefined

    def test_cross_sectional_rank(self):
        p = flat([[3, 1, np.nan, 2], [5, 5, 7, 1], [2, 2, 2, 2], [np.nan, np.nan, np.nan, np.nan]])
        r = D.evaluate("rank(close)", p)
        self.assertSeq(r[0].tolist(), [1, 1 / 3, None, 2 / 3])       # nan is not ranked or counted
        self.assertSeq(r[1].tolist(), [0.625, 0.625, 1, 0.25])       # ties share the average rank
        self.assertSeq(r[2].tolist(), [0.625] * 4)
        self.assertSeq(r[3].tolist(), [None] * 4)
        # each day is ranked on its own: changing another day changes nothing here
        p2 = flat([[3, 1, np.nan, 2], [50, 5, 7, 1], [2, 2, 2, 2], [1, 2, 3, 4]])
        self.assertTrue(np.array_equal(D.evaluate("rank(close)", p2)[0], r[0], equal_nan=True))
        big = random_panel(T=40, N=30, holes=False)
        want = big.C.argsort(axis=1).argsort(axis=1) + 1
        np.testing.assert_allclose(D.evaluate("rank(close)", big), want / 30)

    def test_cross_sectional_zscore(self):
        p = flat([[1, 2, 3, np.nan], [4, 4, 4, 4]])
        z = D.evaluate("zscore(close)", p)
        s = float(np.std([1, 2, 3]))
        self.assertSeq(z[0].tolist(), [-1 / s, 0, 1 / s, None])
        self.assertSeq(z[1].tolist(), [None] * 4)

    def test_elementwise(self):
        p = flat([[-2, 0, 3, np.nan]])
        self.assertSeq(D.evaluate("abs(close)", p)[0].tolist(), [2, 0, 3, None])
        self.assertSeq(D.evaluate("sign(close)", p)[0].tolist(), [-1, 0, 1, None])
        self.assertSeq(D.evaluate("log(close)", p)[0].tolist(), [None, None, float(np.log(3)), None])
        self.assertSeq(D.evaluate("clip(close, -1, 1.5)", p)[0].tolist(), [-1, 0, 1.5, None])
        self.assertSeq(D.evaluate("1 / close", p)[0].tolist(), [-0.5, None, 1 / 3, None])
        self.assertSeq(D.evaluate("close > 0", p)[0].tolist(), [0, 0, 1, None])
        self.assertSeq(D.evaluate("close <= 0", p)[0].tolist(), [1, 1, 0, None])
        self.assertSeq(D.evaluate("where(close > 0, 10, -10)", p)[0].tolist(), [-10, -10, 10, None])
        self.assertSeq(D.evaluate("where(close, close, 99)", p)[0].tolist(), [-2, 99, 3, None])
        self.assertSeq(D.evaluate("-(-close) * 2 - 1 + close / 2", p)[0].tolist(), [-6, -1, 6.5, None])

    def test_seeds_reproduce_the_built_in_factors(self):
        p = random_panel(T=420, N=12, holes=False)
        for name, formula in D.SEEDS.items():
            with self.subTest(name):
                a, b = D.evaluate(formula, p)[260:], F.FACTORS[name](p)[260:]
                np.testing.assert_allclose(a, b, rtol=1e-6, atol=1e-9)

    def test_missing_data_never_gives_inf(self):
        p = random_panel()
        for f in VALID:
            self.assertFalse(np.isinf(D.evaluate(f, p)).any(), f)


@unittest.skipIf(np is None, "numpy not installed")
class DslCausalityTest(unittest.TestCase):
    """The value at row t may only use rows <= t. Like tests/test_factors.py: change the future,
    and nothing at or before the cut may move, not even in the last bit."""

    FORMULAS = VALID + [f"{fn}({'close, volume' if kinds == 'xxn' else 'returns'}, 7)"
                        for fn, (_, kinds) in (D.FUNCS.items() if np is not None else []) if kinds in ("xn", "xxn")] + [
        "rank(returns)", "zscore(volume)", "log(volume)", "abs(returns)", "sign(returns)",
        "clip(returns, -0.01, 0.01)", "where(volume > delay(volume, 1), high, low)",
        "ts_rank(ts_corr(decay_linear(returns, 5), ts_zscore(volume, 9), 12), 30)",
        "rank(ts_max(high, 250) / ts_min(low, 250))",
    ] + (list(D.SEEDS.values()) if np is not None else [])

    def test_every_function_is_covered(self):
        text = " ".join(self.FORMULAS)
        for name in list(D.FUNCS) + list(D.FIELDS):
            self.assertIn(name, text)

    def test_future_does_not_leak(self):
        p = random_panel(T=320, N=24)
        rng = np.random.default_rng(7)
        for cut in (150, 299):
            q = F.Panel(p.dates, p.symbols, *(a.copy() for a in (p.O, p.H, p.L, p.C, p.V)))
            for a in (q.O, q.H, q.L, q.C, q.V):
                a[cut + 1:] *= np.exp(rng.normal(0, 0.5, a[cut + 1:].shape))
            q.C[cut + 5:cut + 9, 3] = np.nan
            for f in self.FORMULAS:
                with self.subTest(f, cut=cut):
                    a, b = D.evaluate(f, p), D.evaluate(f, q)
                    self.assertTrue(np.array_equal(a[:cut + 1], b[:cut + 1], equal_nan=True))

    def test_truncating_equals_perturbing(self):
        # computing on the first k rows gives the same numbers as computing on everything
        p = random_panel(T=320, N=24)
        for f in self.FORMULAS:
            with self.subTest(f):
                self.assertTrue(np.array_equal(D.evaluate(f, A.truncate(p, 200)), D.evaluate(f, p)[:200],
                                               equal_nan=True))

    def test_a_peeking_function_would_be_caught(self):
        # sanity check of the check itself: a negative delay is impossible to write
        self.assertIsNotNone(D.validate("delay(close, -1)"))
        p = random_panel(T=50, N=5, holes=False)
        q = F.Panel(p.dates, p.symbols, p.O, p.H, p.L, p.C.copy(), p.V)
        q.C[31:] *= 2
        peek = lambda pan: F.shift(pan.C, -1)
        self.assertFalse(np.array_equal(peek(p)[:31], peek(q)[:31], equal_nan=True))


@unittest.skipIf(np is None, "numpy not installed")
class CanonicalTest(unittest.TestCase):
    def same(self, a, b):
        self.assertEqual(D.canonicalize(a), D.canonicalize(b))

    def test_dedupes_equivalent_spellings(self):
        self.same("rank(-delta(close,5))", "rank(-(delta(close, 5)))")
        self.same("rank(-delta(close,5))", "  rank( - delta( close , 5 ) )  ")
        self.same("close + open", "open + close")
        self.same("rank(volume) * ts_mean(close, 5)", "ts_mean(close, 5) * rank(volume)")
        self.same("close * 2", "close * 2.0")
        self.same("-(-close)", "close")
        self.same("close > open", "open < close")
        self.same("clip(close, -3, 3)", "clip(close, -3.0, 3.00)")
        self.same("ts_corr(close, volume, 10)", "ts_corr(volume, close, 10)")
        self.same("((close))", "close")

    def test_keeps_different_ideas_apart(self):
        pairs = [("rank(-delta(close,5))", "rank(-delta(close,6))"), ("close - open", "open - close"),
                 ("close / open", "open / close"), ("rank(close)", "zscore(close)"),
                 ("-close", "close"), ("close > open", "close >= open"),
                 ("delay(close, 1)", "delta(close, 1)"), ("(close + open) * high", "close + open * high")]
        for a, b in pairs:
            self.assertNotEqual(D.canonicalize(a), D.canonicalize(b), (a, b))

    def test_canonical_form_is_itself_valid_and_stable(self):
        p = random_panel(T=60, N=6)
        for f in VALID:
            c = D.canonicalize(f)
            self.assertEqual(D.canonicalize(c), c)
            self.assertTrue(np.array_equal(D.evaluate(f, p), D.evaluate(c, p), equal_nan=True), f)


# ---- the agent loop with a fake local model ----------------------------------------------------

PARAMS = {"hold": 1, "min_price": 1.0, "min_dv": 0.0, "min_history": 5, "min_names": 5,
          "validation_years": 0.6, "holdout_years": 0.6, "max_turnover": 2.0}
STORY = "Volume spikes mark attention; liquidity providers are paid by impatient traders."


def hyp(formula, name="h", rationale=STORY, sign=1):
    return {"name": name, "formula": formula, "rationale": rationale, "expected_sign": sign,
            "who_loses": "impatient traders"}


ROUNDS = [
    json.dumps({"hypotheses": [
        hyp("rank(-delta(close,5))", "rev5"), hyp("rank(volume)", "planted"),
        hyp("-ts_std(returns, 20)", "lowvol"), hyp("ts_sum(intraday, 5)", "intra"),
        hyp("__import__('os').system('echo pwned')", "evil"),
        hyp("close / ts_max(high, 60)", "no_story", rationale=""),
    ]}),
    "I could not think of anything.",                 # round 2: junk ...
    "Still nothing, sorry!",                          # ... and junk again after the JSON nudge
    "Here are my ideas:\n```json\n" + json.dumps({"hypotheses": [
        hyp("rank(-(delta(close, 5)))", "rev5_again"),            # same idea as round 1
        hyp("ts_std(returns, 30)", "highvol_flipped", sign=-1),
        hyp("close / ts_max(high, 60)", "near_high"), hyp("-ts_max(returns, 10)", "max"),
        hyp("zscore(overnight)", "gap"), hyp("decay_linear(returns, 8)", "trend"),
        hyp("rank(ts_corr(close, high, 10))", "corr"),
        hyp("open('x')", "open_is_a_field"), "not even an object",
        hyp("rank(volume) + 0 * close.real", "attr"),
    ]}) + "\n```",
]


class FakeModel:
    """Stands in for a mini: an OpenAI-compatible transport that replays ROUNDS."""

    def __init__(self):
        self.prompts = []

    def __call__(self, url, headers, body, timeout):
        self.prompts.append(body["messages"][-1]["content"])
        text = ROUNDS[min(len(self.prompts), len(ROUNDS)) - 1]
        return {"choices": [{"message": {"content": text}}], "usage": {"prompt_tokens": 1, "completion_tokens": 1}}


@unittest.skipIf(np is None, "numpy not installed")
class AgentTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.panel = planted_panel()
        cls.tmp = tempfile.TemporaryDirectory()
        cls.db = str(Path(cls.tmp.name) / "alpha.db")
        cls.log = A.ResearchLog(cls.db)
        cls.model = FakeModel()
        client = llm.Client(urls=["http://mini.invalid/v1"], key="", transport=cls.model, cache_dir=None,
                            retries=0, sleep=lambda s: None)
        # instrument the evaluator: record the last date of every panel the miner computes on
        cls.seen, real = [], A._run_test

        def spy(sub, formula, lo, p):
            cls.seen.append((formula, sub.dates[-1], sub.dates[lo]))
            return real(sub, formula, lo, p)

        A._run_test = spy
        try:
            cls.report = A.mine(cls.panel, cls.log, rounds=3, per_round=6, model="fake-model",
                                params=PARAMS, ask_json=client.ask_json, member="tester")
        finally:
            A._run_test = real
        cls.rows = cls.log.attempts()
        cls.by_name = {r["name"]: r for r in cls.rows if r["name"]}
        cls.splits = cls.log.stored_splits()

    @classmethod
    def tearDownClass(cls):
        cls.log.close()
        cls.tmp.cleanup()

    def test_every_attempt_is_logged(self):
        # 6 in round 1, one failed model call in round 2, 10 in round 3
        self.assertEqual(len(self.rows), 17)
        self.assertEqual([r["round"] for r in self.rows], [1] * 6 + [2] + [3] * 10)
        for r in self.rows:
            self.assertEqual((r["model"], r["prompt_version"], r["member"]), ("fake-model", A.PROMPT_VERSION, "tester"))
            self.assertTrue(r["created"])
        self.assertEqual(self.report["n_attempts"], 17)
        self.assertEqual(self.report["n_trials"], 10)
        self.assertEqual(self.log.n_trials(), 10)
        self.assertEqual([c["tested"] for c in self.report["rounds"]], [4, 0, 6])

    def test_invalid_ones_are_recorded_not_crashed(self):
        bad = {r["name"]: r for r in self.rows if not r["valid"]}
        self.assertEqual(self.report["n_invalid"], 6)
        self.assertIn("only plain function calls", bad["evil"]["error"])
        self.assertIn("rationale", bad["no_story"]["error"])
        self.assertIn("field, not a function", bad["open_is_a_field"]["error"])
        self.assertIn("Attribute", bad["attr"]["error"])
        self.assertIn("not a JSON object", [r for r in self.rows if r["formula"] == "not even an object"][0]["error"])
        llm_fail = [r for r in self.rows if r["round"] == 2][0]
        self.assertIn("llm: LLMError", llm_fail["error"])
        for r in bad.values():
            self.assertIsNone(r["train"])
            self.assertIsNone(r["canonical"])

    def test_duplicates_are_not_counted_twice(self):
        dup = self.by_name["rev5_again"]
        self.assertEqual(dup["duplicate_of"], self.by_name["rev5"]["id"])
        self.assertIsNone(dup["train"])
        self.assertEqual(self.report["n_duplicates"], 1)
        # an idea rejected for having no story can come back with one and is then tested
        self.assertTrue(self.by_name["near_high"]["train"])

    def test_expected_sign_flips_the_formula(self):
        r = self.by_name["highvol_flipped"]
        self.assertEqual((r["formula"], r["expected_sign"]), ("-(ts_std(returns, 30))", -1))

    def test_planted_formula_ranks_first_on_train(self):
        best = self.report["best_train"]
        self.assertEqual(best["formula"], "rank(volume)")
        self.assertGreater(best["stats"]["net_t"], 5)
        others = [r["train"]["net_sharpe"] for r in self.rows if r["train"] and r["name"] != "planted"]
        self.assertEqual(len(others), 9)
        self.assertGreater(best["stats"]["net_sharpe"], max(others) + 1)

    def test_only_gate_passers_reach_validation(self):
        promoted = [r for r in self.rows if r["validation"]]
        self.assertEqual([r["name"] for r in promoted], ["planted"])
        self.assertEqual(promoted[0]["promoted"], 1)
        for r in self.rows:
            if r["train"]:
                self.assertEqual(A.passes_gate(r["train"], PARAMS)[0], bool(r["validation"]), r["formula"])
        v = promoted[0]["validation"]
        self.assertGreaterEqual(v["first"], self.splits.validation_start)
        self.assertLess(v["last"], self.splits.holdout_start)
        self.assertLess(promoted[0]["train"]["last"], self.splits.validation_start)

    def test_gate(self):
        good = {"net_t": 4.0, "turnover": 0.8, "monotone": 0.9, "quantile_ann": [-.1, 0, .1]}
        self.assertTrue(A.passes_gate(good)[0])
        for change in ({"net_t": 2.9}, {"turnover": 1.9}, {"monotone": 0.2}, {"net_t": float("nan")},
                       {"quantile_ann": [.1, 0, -.1]}):
            ok, why = A.passes_gate({**good, **change})
            self.assertFalse(ok)
            self.assertTrue(why)

    def test_report_deflates_by_total_trials(self):
        b = self.report["best_validation"]
        self.assertEqual(b["formula"], "rank(volume)")
        self.assertGreater(b["deflated_sharpe"], 0.95)
        self.assertGreater(b["expected_max_sharpe"], 0)
        # the same validation result, had it been the best of 100,000 tries, is worth less
        from mtc.research import stats as S
        xs = self.log.trials(series=True)[1]["validation_series"]["series"]
        self.assertLess(S.deflated_sharpe(xs, 10 ** 5, 1 / len(xs)), S.deflated_sharpe(xs, 10, 1 / len(xs)) + 1e-12)
        self.assertIsNotNone(self.report["pbo"])                  # 10 >= 8 tested candidates
        self.assertEqual(self.report["pbo"]["n_trials"], 10)
        self.assertLess(self.report["pbo"]["pbo"], 0.2)           # a real effect: the winner stays the winner
        text = A.fmt_report(self.report)
        self.assertIn("deflated Sharpe", text)
        self.assertIn("10 trials", text)
        self.assertIn("PBO", text)

    def test_miner_never_touches_holdout(self):
        h = np.datetime64(self.splits.holdout_start)
        self.assertEqual(len(self.seen), 11)                      # 10 train + 1 validation
        for formula, last, first in self.seen:
            self.assertLess(last, h, formula)
        train_end = np.datetime64(self.splits.validation_start)
        self.assertEqual(sum(1 for _, last, _ in self.seen if last < train_end), 10)
        self.assertGreater(self.panel.dates[-1], h)               # the holdout does exist
        with self.assertRaises(A.HoldoutError):
            A.evaluate_formula(self.panel, "rank(volume)", "holdout", PARAMS, self.splits)
        with self.assertRaises(A.HoldoutError):
            A.evaluate_and_log(self.panel, self.log, "rank(volume)", "holdout", PARAMS)

    def test_prompt_contents(self):
        first, last = self.model.prompts[0], self.model.prompts[-1]
        self.assertEqual(len(self.model.prompts), 4)              # round 2 asked twice (JSON nudge)
        for needle in ("economic rationale is REQUIRED", "ts_corr(x,y,n)", "vwap_proxy", "who_loses",
                       "expected_sign", "-ts_std(returns, 60)", "Propose 6 new hypotheses"):
            self.assertIn(needle, first)
        self.assertNotIn("RESULTS SO FAR", first)
        self.assertIn("ONLY one JSON object", self.model.prompts[2])
        self.assertIn("RESULTS SO FAR (4 formulas tested", last)
        self.assertIn("rank(volume)   net Sharpe", last)
        self.assertIn("turnover", last)
        self.assertIn("RECENTLY REJECTED", last)
        self.assertLess(last.index("Best:"), last.index("rank(volume)   net Sharpe"))
        self.assertNotIn(self.splits.holdout_start, last)

    def test_splits_are_fixed_once(self):
        longer = planted_panel(T=1000)
        self.assertEqual(self.log.splits(longer.dates, PARAMS), self.splits)   # new data extends the holdout only
        other = A.ResearchLog(self.db)                                          # a second member, same file
        self.assertEqual(other.stored_splits(), self.splits)
        other.close()
        tiny = planted_panel(T=120)
        with self.assertRaises(ValueError):
            self.log.splits(tiny.dates, PARAMS)

    def test_zz_holdout_once_only(self):
        planted, noise = self.by_name["planted"], self.by_name["lowvol"]
        with self.assertRaises(A.HoldoutError):                   # never validated
            A.holdout_evaluate(self.panel, self.log, noise["id"])
        with self.assertRaises(A.HoldoutError):                   # invalid attempt
            A.holdout_evaluate(self.panel, self.log, self.by_name["evil"]["id"])
        with self.assertRaises(A.HoldoutError):
            A.holdout_evaluate(self.panel, self.log, 10 ** 6)
        self.assertEqual(self.log.holdout_tests(), [])

        out = A.holdout_evaluate(self.panel, self.log, planted["id"], member="tester")
        self.assertGreaterEqual(out["stats"]["first"], self.splits.holdout_start)
        self.assertGreater(out["stats"]["net_t"], 3)              # the planted edge is real out of sample
        self.assertEqual(out["n_trials"], self.log.n_trials())
        recs = self.log.holdout_tests()
        self.assertEqual([(r["attempt_id"], r["member"]) for r in recs], [(planted["id"], "tester")])

        with self.assertRaises(A.HoldoutError) as cm:             # the same id again
            A.holdout_evaluate(self.panel, self.log, planted["id"])
        self.assertIn("already tested", str(cm.exception))
        again = A.ResearchLog(self.db)                            # ... also from a fresh process
        with self.assertRaises(A.HoldoutError):
            A.holdout_evaluate(self.panel, again, planted["id"])
        # the same idea re-spelled does not get a new id to try with
        row = A.evaluate_and_log(self.panel, again, "rank( (volume) )", "validation", PARAMS)
        self.assertEqual(row["id"], planted["id"])
        self.assertEqual(len(again.holdout_tests()), 1)
        # the record cannot be edited or removed through the database
        for sql in ("DELETE FROM holdout", "UPDATE holdout SET stats='{}'", "DELETE FROM attempts"):
            with self.assertRaises(sqlite3.DatabaseError):
                with again.db:
                    again.db.execute(sql)
        self.assertEqual(len(again.holdout_tests()), 1)
        again.close()


@unittest.skipIf(np is None, "numpy not installed")
class EvalAndCliTest(unittest.TestCase):
    def setUp(self):
        self.panel = planted_panel(T=700, N=40, seed=5)
        self.log = A.ResearchLog()

    def test_manual_eval_is_logged_and_gated(self):
        row = A.evaluate_and_log(self.panel, self.log, "rank(-delta(close, 5))", "validation", PARAMS, member="m")
        self.assertEqual(row["model"], "manual")
        self.assertFalse(row["gate"][0])
        self.assertIsNone(row["validation"])                      # failed the gate: validation not run
        self.assertEqual(self.log.n_trials(), 1)
        A.evaluate_and_log(self.panel, self.log, "rank(-(delta(close,5)))", "train", PARAMS)
        self.assertEqual(self.log.n_trials(), 1)                  # same idea: still one trial
        good = A.evaluate_and_log(self.panel, self.log, "log(volume)", "validation", PARAMS)
        self.assertTrue(good["validation"])
        self.assertEqual(self.log.n_trials(), 2)
        other = A.evaluate_and_log(self.panel, self.log, "log(volume)", "train", {**PARAMS, "quantiles": 4})
        self.assertNotEqual(other["id"], good["id"])              # other settings = another trial
        self.assertEqual(self.log.n_trials(), 3)
        with self.assertRaises(D.DSLError):
            A.evaluate_and_log(self.panel, self.log, "close.values", "train", PARAMS)
        self.assertEqual(len(self.log.attempts()), 4)
        self.assertEqual(self.log.attempts()[-1]["valid"], 0)

    def test_evaluate_formula_is_json_friendly_and_split_aware(self):
        sp = A.make_splits(self.panel.dates, 0.6, 0.6)
        tr = A.evaluate_formula(self.panel, "log(volume)", "train", PARAMS, sp.as_dict())
        va = A.evaluate_formula(self.panel, "log(volume)", "validation", PARAMS, sp)
        json.dumps(tr)
        self.assertLess(tr["last"], sp.validation_start)
        self.assertGreaterEqual(va["first"], sp.validation_start)
        self.assertLess(va["last"], sp.holdout_start)
        self.assertEqual(len(tr["series"]), tr["n"])
        # a train result does not depend on anything after the train period
        p2 = planted_panel(T=700, N=40, seed=5)
        lo = sp.bounds(p2.dates, "validation")[0]
        for a in (p2.O, p2.H, p2.L, p2.C, p2.V):
            a[lo:] *= 3.0
        self.assertEqual(A.evaluate_formula(p2, "log(volume)", "train", PARAMS, sp)["series"], tr["series"])
        with self.assertRaises(ValueError):
            A.evaluate_formula(self.panel, "log(volume)", "train", {"no_such": 1})

    def test_mine_survives_a_dead_endpoint(self):
        def dead(prompt, schema_hint, **kw):
            raise ConnectionRefusedError("no mini here")
        rep = A.mine(self.panel, self.log, rounds=2, per_round=3, params=PARAMS, ask_json=dead)
        self.assertEqual((rep["n_attempts"], rep["n_trials"]), (2, 0))
        self.assertIsNone(rep["best_validation"])
        self.assertIn("none", A.fmt_report(rep))

    def test_cli_commands(self):
        from mtc import cli
        with tempfile.TemporaryDirectory() as d:
            log = A.ResearchLog(Path(d) / "alpha.db")
            A.evaluate_and_log(self.panel, log, "log(volume)", "validation", PARAMS, rationale=STORY)
            log.add("close.x", False, error="Attribute is not allowed in a formula")
            log.close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                cli.main(["--state", d, "alpha-log", "--top", "5", "--all"])
                cli.main(["--state", d, "alpha-eval", "--reference"])
            text = out.getvalue()
            self.assertIn("log(volume)", text)
            self.assertIn("INVALID", text)
            self.assertIn("1 formulas tested", text)
            self.assertIn("ts_corr(x,y,n)", text)
            for argv in (["alpha-holdout", "1", "--yes", "--prices", str(Path(d) / "none")],
                         ["alpha-mine", "--prices", str(Path(d) / "none")],
                         ["alpha-eval", "rank(close)", "--band", "oops", "--prices", d]):
                with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                    cli.main(["--state", d] + argv)


if __name__ == "__main__":
    unittest.main()
