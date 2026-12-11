"""A SAFE formula language for cross-sectional signals, so a language model (or a member) can
propose a factor as text and we can test it WITHOUT executing any code it wrote.

    rank(-delta(close, 5))                      5-day reversal
    -ts_std(returns, 60)                        low volatility
    rank(ts_corr(rank(volume), rank(close), 10))

A formula is parsed with ast.parse(mode="eval") and then walked against a strict whitelist. It
is never compiled or eval()'d. Only these are allowed:

  numbers        ints and floats
  fields         open high low close volume returns dollar_volume vwap_proxy overnight intraday
  operators      + - * /   unary -   comparisons < <= > >= == != (give 1.0 / 0.0)
  time series    delay(x,n) delta(x,n) ts_mean(x,n) ts_std(x,n) ts_sum(x,n) ts_max(x,n)
                 ts_min(x,n) ts_rank(x,n) ts_zscore(x,n) ts_corr(x,y,n) decay_linear(x,n)
  cross-section  rank(x) zscore(x)                (across stocks, separately for each day)
  elementwise    log(x) abs(x) sign(x) clip(x,lo,hi) where(cond,a,b)

n is a literal whole number of days from 1 to 504. Everything else is rejected with DSLError:
attribute access, subscripts, lambdas, comprehensions, keyword or starred arguments, strings,
any other name or call (a field such as `open` is not callable), and formulas that are too
long, too deep or have too many nodes.

evaluate(formula, panel) returns a (T, N) array, CAUSAL by construction: the value at row t
uses rows <= t only (every time-series function looks backwards; rank/zscore work within a
day). Higher = buy, the same convention as mtc.research.factors.FACTORS.

canonicalize(formula) gives a normalized text form, equal for formulas that are the same idea
written differently (spacing, redundant brackets, 5 vs 5.0, a+b vs b+a, --x), so the research
log counts an idea once.

Missing data: a rolling window needs about two thirds of its days present, otherwise the value
is nan. Division by zero, log of a non-positive number and the like give nan, never inf.
"""
from __future__ import annotations

import ast
import math

import numpy as np

MAX_CHARS = 400
MAX_NODES = 80
MAX_DEPTH = 12
MAX_WINDOW = 504
MAX_CONST = 1e12


class DSLError(ValueError):
    """The formula is not valid in the factor language."""


# ---- fields ------------------------------------------------------------------------------------

def _div(a, b):
    with np.errstate(all="ignore"):
        out = np.asarray(a / b, dtype=float)
    return np.where(np.isfinite(out), out, np.nan)


def _shift(a: np.ndarray, n: int) -> np.ndarray:
    out = np.full(a.shape, np.nan)
    if n == 0:
        out[:] = a
    elif n < len(a):
        out[n:] = a[:-n]
    return out


FIELDS = {
    "open": lambda p: p.O,
    "high": lambda p: p.H,
    "low": lambda p: p.L,
    "close": lambda p: p.C,
    "volume": lambda p: p.V,
    "returns": lambda p: _div(p.C, _shift(p.C, 1)) - 1,          # close-to-close
    "dollar_volume": lambda p: p.C * p.V,
    "vwap_proxy": lambda p: (p.H + p.L + p.C) / 3,
    "overnight": lambda p: _div(p.O, _shift(p.C, 1)) - 1,        # prior close -> open
    "intraday": lambda p: _div(p.C, p.O) - 1,                    # open -> close
}

FIELD_DOCS = {
    "open": "opening price", "high": "day high", "low": "day low", "close": "closing price",
    "volume": "shares traded", "returns": "close-to-close return, close/delay(close,1)-1",
    "dollar_volume": "close*volume", "vwap_proxy": "(high+low+close)/3",
    "overnight": "open/delay(close,1)-1", "intraday": "close/open-1",
}


# ---- functions (all causal) ---------------------------------------------------------------------

def _minp(n: int) -> int:
    return max(1, (2 * n + 2) // 3)


def _csum(a: np.ndarray) -> np.ndarray:
    """Cumulative sum down the rows with a leading zero row (nan counted as 0)."""
    out = np.zeros((a.shape[0] + 1,) + a.shape[1:])
    np.cumsum(np.nan_to_num(a, nan=0.0), axis=0, out=out[1:])
    return out


def _wsum(cs: np.ndarray, n: int) -> np.ndarray:
    """Sum over the last n rows (fewer at the start) from a _csum array."""
    T = cs.shape[0] - 1
    lo = np.maximum(np.arange(1, T + 1) - n, 0)
    return cs[1:] - cs[lo]


def _moments(x: np.ndarray, n: int):
    ok = ~np.isnan(x)
    cnt = _wsum(_csum(ok.astype(float)), n)
    s = _wsum(_csum(x), n)
    return ok, cnt, s


def ts_sum(x, n):
    _, cnt, s = _moments(x, n)
    return np.where(cnt >= _minp(n), s, np.nan)


def ts_mean(x, n):
    _, cnt, s = _moments(x, n)
    return np.where(cnt >= _minp(n), _div(s, cnt), np.nan)


def ts_std(x, n):
    """Population standard deviation over the window, like factors.rolling(.., "std")."""
    _, cnt, s = _moments(x, n)
    s2 = _wsum(_csum(x * x), n)
    with np.errstate(all="ignore"):
        m2 = s2 / cnt
        var = m2 - (s / cnt) ** 2
        var = np.where(var <= 1e-10 * m2, 0.0, var)                      # float noise -> exactly 0
        out = np.sqrt(var)
    return np.where((cnt >= _minp(n)) & np.isfinite(out), out, np.nan)


def ts_zscore(x, n):
    return _div(x - ts_mean(x, n), ts_std(x, n))


def _extreme(x, n, fn):
    out = x.copy()
    cnt = (~np.isnan(x)).astype(np.int32)
    T = len(x)
    for k in range(1, min(n, T)):
        out[k:] = fn(out[k:], x[:T - k])
        cnt[k:] += ~np.isnan(x[:T - k])
    return np.where(cnt >= _minp(n), out, np.nan)


def ts_max(x, n):
    return _extreme(x, n, np.fmax)


def ts_min(x, n):
    return _extreme(x, n, np.fmin)


def ts_rank(x, n):
    """Where today's value sits among the last n days: share of them <= today, in (0, 1]."""
    T = len(x)
    le = np.zeros(x.shape, np.int32)
    cnt = np.zeros(x.shape, np.int32)
    with np.errstate(invalid="ignore"):
        for k in range(min(n, T)):
            past = x[:T - k]
            le[k:] += past <= x[k:]
            cnt[k:] += ~np.isnan(past)
    return np.where((cnt >= _minp(n)) & ~np.isnan(x), _div(le, cnt), np.nan)


def decay_linear(x, n):
    """Weighted average of the last n days, weights n (today) down to 1 (n-1 days ago)."""
    T = len(x)
    num = np.zeros(x.shape)
    den = np.zeros(x.shape)
    cnt = np.zeros(x.shape, np.int32)
    for k in range(min(n, T)):
        past = x[:T - k]
        ok = ~np.isnan(past)
        num[k:] += np.where(ok, past, 0.0) * (n - k)
        den[k:] += ok * (n - k)
        cnt[k:] += ok
    return np.where(cnt >= _minp(n), _div(num, den), np.nan)


def ts_corr(x, y, n):
    """Rolling Pearson correlation over days where both are present."""
    ok = ~(np.isnan(x) | np.isnan(y))
    a, b = np.where(ok, x, np.nan), np.where(ok, y, np.nan)
    cnt = _wsum(_csum(ok.astype(float)), n)
    sa, sb = _wsum(_csum(a), n), _wsum(_csum(b), n)
    saa, sbb, sab = _wsum(_csum(a * a), n), _wsum(_csum(b * b), n), _wsum(_csum(a * b), n)
    with np.errstate(all="ignore"):
        va, vb = saa / cnt - (sa / cnt) ** 2, sbb / cnt - (sb / cnt) ** 2
        cov = sab / cnt - (sa / cnt) * (sb / cnt)
        flat = (va <= 1e-10 * saa / cnt) | (vb <= 1e-10 * sbb / cnt)
        c = cov / np.sqrt(va * vb)
    c = np.where(flat | ~np.isfinite(c), np.nan, np.clip(c, -1.0, 1.0))
    return np.where(cnt >= max(3, _minp(n)), c, np.nan)


def delay(x, n):
    return _shift(x, n)


def delta(x, n):
    return x - _shift(x, n)


def rank(x):
    """Cross-sectional percentile rank within each day, in (0, 1]; ties share the average rank."""
    T, N = x.shape
    ok = ~np.isnan(x)
    order = np.argsort(x, axis=1, kind="stable")                 # nans sort last
    sv = np.take_along_axis(x, order, axis=1)
    pos = np.broadcast_to(np.arange(N), (T, N))
    new = np.ones((T, N), bool)
    new[:, 1:] = sv[:, 1:] != sv[:, :-1]
    first = np.maximum.accumulate(np.where(new, pos, 0), axis=1)
    is_last = np.ones((T, N), bool)
    is_last[:, :-1] = new[:, 1:]
    last = np.minimum.accumulate(np.where(is_last, pos, N - 1)[:, ::-1], axis=1)[:, ::-1]
    avg = (first + last) / 2 + 1
    r = np.empty((T, N))
    np.put_along_axis(r, order, avg, axis=1)
    return np.where(ok, _div(r, ok.sum(axis=1, keepdims=True)), np.nan)


def zscore(x):
    """Cross-sectional z-score within each day."""
    ok = ~np.isnan(x)
    cnt = ok.sum(axis=1, keepdims=True)
    with np.errstate(all="ignore"):
        m = np.where(ok, x, 0.0).sum(axis=1, keepdims=True) / cnt
        sd = np.sqrt((np.where(ok, x - m, 0.0) ** 2).sum(axis=1, keepdims=True) / cnt)
    return _div(x - m, sd)


def _log(x):
    with np.errstate(all="ignore"):
        out = np.log(x)
    return np.where(np.isfinite(out), out, np.nan)


def _where(cond, a, b):
    out = np.where(cond != 0, a, b)
    return np.where(np.isnan(cond), np.nan, out)


# name -> (implementation, argument kinds). "x" = expression, "n" = literal window, "c" = literal number
FUNCS = {
    "delay": (delay, "xn"), "delta": (delta, "xn"),
    "ts_mean": (ts_mean, "xn"), "ts_std": (ts_std, "xn"), "ts_sum": (ts_sum, "xn"),
    "ts_max": (ts_max, "xn"), "ts_min": (ts_min, "xn"), "ts_rank": (ts_rank, "xn"),
    "ts_zscore": (ts_zscore, "xn"), "decay_linear": (decay_linear, "xn"),
    "ts_corr": (ts_corr, "xxn"),
    "rank": (rank, "x"), "zscore": (zscore, "x"),
    "log": (_log, "x"), "abs": (np.abs, "x"), "sign": (np.sign, "x"),
    "clip": (lambda x, lo, hi: np.clip(x, lo, hi), "xcc"),
    "where": (_where, "xxx"),
}

FUNC_DOCS = {
    "delay(x,n)": "x as of n days ago",
    "delta(x,n)": "x minus x n days ago",
    "ts_mean(x,n)": "mean of the last n days", "ts_std(x,n)": "standard deviation of the last n days",
    "ts_sum(x,n)": "sum of the last n days", "ts_max(x,n)": "max of the last n days",
    "ts_min(x,n)": "min of the last n days",
    "ts_rank(x,n)": "today's percentile among its own last n days, 0..1",
    "ts_zscore(x,n)": "(x - ts_mean) / ts_std over n days",
    "ts_corr(x,y,n)": "correlation of x and y over the last n days",
    "decay_linear(x,n)": "weighted mean of the last n days, recent days weigh more",
    "rank(x)": "percentile rank across stocks on the same day, 0..1",
    "zscore(x)": "z-score across stocks on the same day",
    "log(x)": "natural log (nan if x <= 0)", "abs(x)": "absolute value", "sign(x)": "-1, 0 or 1",
    "clip(x,lo,hi)": "limit x to [lo, hi] (lo, hi are numbers)",
    "where(cond,a,b)": "a where cond is true (non-zero), else b",
}

_BINOPS = {ast.Add: "+", ast.Sub: "-", ast.Mult: "*", ast.Div: "/"}
_CMPOPS = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!="}
_CMP_FN = {"<": np.less, "<=": np.less_equal, ">": np.greater, ">=": np.greater_equal,
           "==": np.equal, "!=": np.not_equal}
_FLIP = {"<": ">", "<=": ">=", ">": "<", ">=": "<=", "==": "==", "!=": "!="}


# ---- parse + validate --------------------------------------------------------------------------

def _number(node) -> float | None:
    """The value of a literal number, with an optional leading minus; else None."""
    neg = False
    while isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        neg, node = not neg, node.operand
    if isinstance(node, ast.Constant) and type(node.value) in (int, float):
        return -float(node.value) if neg else float(node.value)
    return None


def _check(node, depth: int, count: list) -> bool:
    """Validate one node; returns True if the subtree references a field."""
    count[0] += 1
    if count[0] > MAX_NODES:
        raise DSLError(f"formula too big (more than {MAX_NODES} nodes)")
    if depth > MAX_DEPTH:
        raise DSLError(f"formula nested too deeply (more than {MAX_DEPTH} levels)")
    if isinstance(node, ast.Constant):
        v = node.value
        if type(v) not in (int, float):
            raise DSLError(f"only numbers are allowed as constants, not {type(v).__name__} {v!r}")
        if abs(v) > MAX_CONST or not math.isfinite(v):
            raise DSLError(f"constant {repr(v)[:24]} out of range")
        return False
    if isinstance(node, ast.Name):
        if node.id in FIELDS:
            return True
        if node.id in FUNCS:
            raise DSLError(f"{node.id} is a function; call it, e.g. {node.id}(...)")
        raise DSLError(f"unknown name {node.id!r}; fields are {', '.join(FIELDS)}")
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, ast.USub):
            raise DSLError(f"operator {type(node.op).__name__} is not allowed (only unary minus)")
        return _check(node.operand, depth + 1, count)
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _BINOPS:
            raise DSLError(f"operator {type(node.op).__name__} is not allowed (only + - * /)")
        a = _check(node.left, depth + 1, count)
        b = _check(node.right, depth + 1, count)
        return a or b
    if isinstance(node, ast.Compare):
        if len(node.ops) != 1 or type(node.ops[0]) not in _CMPOPS:
            raise DSLError("only a single comparison with < <= > >= == != is allowed")
        a = _check(node.left, depth + 1, count)
        b = _check(node.comparators[0], depth + 1, count)
        return a or b
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            raise DSLError("only plain function calls like ts_mean(x, 5) are allowed")
        name = node.func.id
        if name not in FUNCS:
            hint = " (it is a field, not a function)" if name in FIELDS else ""
            raise DSLError(f"{name!r} is not an allowed function{hint}")
        if node.keywords:
            raise DSLError(f"{name}: keyword arguments are not allowed")
        kinds = FUNCS[name][1]
        if len(node.args) != len(kinds):
            raise DSLError(f"{name} takes {len(kinds)} argument(s), got {len(node.args)}")
        has_field = False
        for arg, kind in zip(node.args, kinds):
            if isinstance(arg, ast.Starred):
                raise DSLError(f"{name}: starred arguments are not allowed")
            if kind == "n":
                count[0] += 1
                if not (isinstance(arg, ast.Constant) and type(arg.value) is int):
                    raise DSLError(f"{name}: the window must be a literal whole number, e.g. {name}(x, 5)")
                if not 1 <= arg.value <= MAX_WINDOW:
                    raise DSLError(f"{name}: window {arg.value} out of range 1..{MAX_WINDOW}")
            elif kind == "c":
                count[0] += 1
                v = _number(arg)
                if v is None or abs(v) > MAX_CONST or not math.isfinite(v):
                    raise DSLError(f"{name}: bounds must be literal numbers, e.g. clip(x, -3, 3)")
            else:
                has_field |= _check(arg, depth + 1, count)
        if name == "clip" and _number(node.args[1]) > _number(node.args[2]):
            raise DSLError("clip: lo must not be above hi")
        return has_field
    raise DSLError(f"{type(node).__name__} is not allowed in a formula")


def parse(formula: str) -> ast.expr:
    """Parse and validate. Returns the checked expression node; raises DSLError otherwise."""
    if not isinstance(formula, str):
        raise DSLError("formula must be text")
    text = formula.strip()
    if not text:
        raise DSLError("empty formula")
    if len(text) > MAX_CHARS:
        raise DSLError(f"formula too long (more than {MAX_CHARS} characters)")
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError) as e:
        raise DSLError(f"cannot parse: {getattr(e, 'msg', None) or e}") from None
    if not _check(tree.body, 1, [0]):
        raise DSLError("formula must use at least one data field (" + ", ".join(FIELDS) + ")")
    return tree.body


def validate(formula: str) -> str | None:
    """None if the formula is valid, else the reason it is not."""
    try:
        parse(formula)
        return None
    except DSLError as e:
        return str(e)


# ---- canonical form ----------------------------------------------------------------------------

def _num_text(v: float) -> str:
    return repr(int(v)) if float(v).is_integer() else repr(float(v))


def _canon(node) -> str:
    if isinstance(node, ast.Constant):
        return _num_text(node.value)
    if isinstance(node, ast.Name):
        return node.id
    if isinstance(node, ast.UnaryOp):
        num = _number(node)
        if num is not None:
            return _num_text(num)
        inner = node.operand
        if isinstance(inner, ast.UnaryOp):                       # --x is x
            return _canon(inner.operand)
        return f"(-{_canon(inner)})"
    if isinstance(node, ast.BinOp):
        op = _BINOPS[type(node.op)]
        a, b = _canon(node.left), _canon(node.right)
        if op in "+*" and b < a:                                 # a+b is b+a
            a, b = b, a
        return f"({a}{op}{b})"
    if isinstance(node, ast.Compare):
        op = _CMPOPS[type(node.ops[0])]
        a, b = _canon(node.left), _canon(node.comparators[0])
        if op in (">", ">="):                                    # a>b is b<a
            a, b, op = b, a, _FLIP[op]
        elif op in ("==", "!=") and b < a:
            a, b = b, a
        return f"({a}{op}{b})"
    name, kinds = node.func.id, FUNCS[node.func.id][1]
    args = [str(a.value) if k == "n" else _num_text(_number(a)) if k == "c" else _canon(a)
            for a, k in zip(node.args, kinds)]
    if name == "ts_corr" and args[1] < args[0]:                  # symmetric
        args[0], args[1] = args[1], args[0]
    return f"{name}({','.join(args)})"


def canonicalize(formula: str) -> str:
    """Normalized text of a valid formula: the same for equivalent spellings."""
    return _canon(parse(formula))


# ---- evaluate ----------------------------------------------------------------------------------

def _eval(node, panel, memo: dict):
    if isinstance(node, ast.Constant):
        return float(node.value)
    key = _canon(node)
    if key in memo:
        return memo[key]
    shape = panel.C.shape

    def arr(v):
        return v if isinstance(v, np.ndarray) else np.full(shape, float(v))

    if isinstance(node, ast.Name):
        out = np.asarray(FIELDS[node.id](panel), dtype=float)
    elif isinstance(node, ast.UnaryOp):
        out = -_eval(node.operand, panel, memo)
    elif isinstance(node, ast.BinOp):
        a, b = _eval(node.left, panel, memo), _eval(node.right, panel, memo)
        op = _BINOPS[type(node.op)]
        if op == "/":
            out = _div(arr(a), b)
        else:
            with np.errstate(all="ignore"):
                out = a + b if op == "+" else a - b if op == "-" else a * b
    elif isinstance(node, ast.Compare):
        a, b = arr(_eval(node.left, panel, memo)), arr(_eval(node.comparators[0], panel, memo))
        with np.errstate(invalid="ignore"):
            out = _CMP_FN[_CMPOPS[type(node.ops[0])]](a, b).astype(float)
        out[np.isnan(a) | np.isnan(b)] = np.nan
    else:
        fn, kinds = FUNCS[node.func.id]
        args = [a.value if k == "n" else _number(a) if k == "c" else arr(_eval(a, panel, memo))
                for a, k in zip(node.args, kinds)]
        with np.errstate(all="ignore"):
            out = fn(*args)
    if isinstance(out, np.ndarray):
        out = np.where(np.isfinite(out), out, np.nan)
        memo[key] = out
    return out


def evaluate(formula: str, panel) -> np.ndarray:
    """(T, N) float array of scores for a mtc.research.factors.Panel. nan = no opinion."""
    node = parse(formula)
    out = _eval(node, panel, {})
    return np.array(out, dtype=float, copy=True)


# FACTORS from mtc.research.factors written in this language (seed examples for the miner)
SEEDS = {
    "rev_5": "-(close / delay(close, 5) - 1)",
    "rev_21": "-(close / delay(close, 21) - 1)",
    "mom_12_1": "delay(close, 21) / delay(close, 252) - 1",
    "lowvol": "-ts_std(returns, 60)",
    "max": "-ts_max(returns, 21)",
    "overnight_rev": "-ts_sum(overnight, 5)",
    "intraday_mom": "ts_sum(intraday, 5)",
    "high_52w": "close / ts_max(high, 252)",
    "volume_shock": "-(log(ts_mean(volume, 5) + 1) - log(delay(ts_mean(volume, 60), 5) + 1))",
}


def reference() -> str:
    """The language reference as text (goes into the miner's prompt and `mtc alpha-eval --help`)."""
    lines = ["FIELDS (one value per stock per day):"]
    lines += [f"  {k:14} {v}" for k, v in FIELD_DOCS.items()]
    lines += ["FUNCTIONS (n = literal whole number of days, 1..%d):" % MAX_WINDOW]
    lines += [f"  {k:20} {v}" for k, v in FUNC_DOCS.items()]
    lines += ["OPERATORS: + - * /, unary minus, comparisons < <= > >= == != (give 1 or 0).",
              "Nothing else exists: no **, no and/or, no attributes, no indexing, no strings, no other names."]
    return "\n".join(lines)
