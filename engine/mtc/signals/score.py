"""Score text with the local models on the Mac minis.

Every (item, symbol) is asked once per (kind, model, prompt_version) and the answer is stored,
so backtests are reproducible and re-running only scores new items. Changing PROMPT_V1's wording
changes the signal: add PROMPT_V2 and score with prompt_version="v2" instead of editing it.
"""
from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta

from .. import llm
from .store import SignalStore

SYSTEM_V1 = ("You are an equity analyst. You read one news item and judge its likely effect on "
             "one stock's price. You answer with JSON only, no other text.")

PROMPT_V1 = """Stock: {symbol}
Published: {ts} UTC
Headline: {headline}
Summary: {body}

How is this news likely to move {symbol}'s stock price?
Return ONLY this JSON object and nothing else:
{{"sentiment": <number from -1 (very negative) to 1 (very positive)>, "relevance": <number from 0 (not about {symbol}) to 1 (directly about {symbol})>, "horizon": "<intraday|days|weeks>", "reason": "<under 15 words>"}}"""

PROMPTS = {"v1": (SYSTEM_V1, PROMPT_V1)}
HORIZONS = ("intraday", "days", "weeks")


def _first_json_object(text: str) -> str | None:
    """The first balanced {...} block in text, respecting strings (so braces in 'reason' are ok)."""
    start = text.find("{")
    while start != -1:
        depth, in_str, esc = 0, False, False
        for i in range(start, len(text)):
            c = text[i]
            if in_str:
                if esc:
                    esc = False
                elif c == "\\":
                    esc = True
                elif c == '"':
                    in_str = False
            elif c == '"':
                in_str = True
            elif c == "{":
                depth += 1
            elif c == "}":
                depth -= 1
                if depth == 0:
                    return text[start:i + 1]
        start = text.find("{", start + 1)
    return None


def _clamp(x: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, x))


def parse_response(text: str) -> dict | None:
    """Model output -> {"sentiment", "relevance", "horizon", "reason"} with ranges clamped,
    or None if no usable JSON is in it."""
    if not isinstance(text, str):
        return None
    block = _first_json_object(text)
    if block is None:
        return None
    try:
        d = json.loads(block)
        s, r = float(d["sentiment"]), float(d["relevance"])
    except (ValueError, KeyError, TypeError):
        return None
    if s != s or r != r:                     # NaN
        return None
    horizon = str(d.get("horizon", "days")).strip().lower()
    return {"sentiment": _clamp(s, -1.0, 1.0), "relevance": _clamp(r, 0.0, 1.0),
            "horizon": horizon if horizon in HORIZONS else "days",
            "reason": " ".join(str(d.get("reason", "")).split()[:15])}


def endpoint_ask(base_url: str, key: str | None = None, timeout: float = 600):
    """An ask() bound to one OpenAI-compatible endpoint (e.g. "http://research-2:8080/v1"),
    instead of whatever MTC_LLM_URL points at. `key` defaults to MTC_LLM_KEY."""
    import os
    import urllib.request
    url = base_url.rstrip("/") + "/chat/completions"
    if not url.startswith(("http://", "https://")):
        raise ValueError(f"endpoint must be an http(s) URL, got {base_url!r}")

    def ask(prompt, model="default", system=None, temperature=0.2, max_tokens=1024):
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body = json.dumps({"model": model, "messages": msgs, "temperature": temperature,
                           "max_tokens": max_tokens}).encode()
        req = urllib.request.Request(url, data=body, headers={
            "Content-Type": "application/json",
            "Authorization": f"Bearer {key if key is not None else os.environ.get('MTC_LLM_KEY', '')}"})
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return json.loads(r.read())["choices"][0]["message"]["content"]
    return ask


def score_items(store: SignalStore, kind: str = "news_sentiment", model: str = "default",
                prompt_version: str = "v1", ask=llm.ask, latency: timedelta = timedelta(minutes=5),
                workers: int = 4, symbols: list[str] | None = None, since=None,
                max_items: int | None = None, endpoints: list | None = None) -> dict:
    """Score every unscored (item, symbol). value = sentiment x relevance, stamped at
    publish time + latency. Failures are counted and skipped, never fatal.
    Returns {"scored", "errors", "pending"}.

    endpoints: model servers to spread the load over, as base URLs ("http://research-2:8080/v1")
    or ask()-like callables. Requests go round-robin; if one server fails, the request is tried
    on the others before it counts as an error. When given, `ask` is not used."""
    if prompt_version not in PROMPTS:
        raise ValueError(f"unknown prompt_version {prompt_version!r}; known: {sorted(PROMPTS)}")
    system, template = PROMPTS[prompt_version]
    want = {s.upper() for s in symbols} if symbols else None
    done = store.scored(kind, model, prompt_version)
    jobs = []
    for it in store.items(since=since, unscored_for=(kind, model, prompt_version)):
        for sym in it["symbols"]:
            if (it["id"], sym) in done or (want and sym not in want):
                continue
            jobs.append((it, sym))
    if max_items is not None:
        jobs = jobs[:max_items]

    asks = [endpoint_ask(e) if isinstance(e, str) else e for e in endpoints] if endpoints else [ask]

    def run(numbered):
        n, job = numbered
        it, sym = job
        prompt = template.format(symbol=sym, ts=it["ts"].strftime("%Y-%m-%d %H:%M"),
                                 headline=it["headline"][:500], body=(it["body"] or "")[:2000])
        raw, err = None, None
        for k in range(len(asks)):           # start at this job's server, fall over to the rest
            try:
                raw = asks[(n + k) % len(asks)](prompt, model=model, system=system, temperature=0.0, max_tokens=200)
                err = None
                break
            except Exception as e:           # a dead mini or timeout must not stop the batch
                err = f"{type(e).__name__}: {e}"
        if err is not None:
            return job, None, err
        parsed = parse_response(raw)
        return job, parsed, None if parsed else f"unparseable: {str(raw)[:120]!r}"

    scored, errors, samples = 0, 0, []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        for (it, sym), parsed, err in pool.map(run, enumerate(jobs)):
            if parsed is None:
                errors += 1
                if len(samples) < 3:
                    samples.append(err)
                continue
            store.add_signal(it["id"], sym, kind, it["ts"] + latency,
                             parsed["sentiment"] * parsed["relevance"],
                             {**parsed, "model": model, "headline": it["headline"][:200]},
                             model=model, prompt_version=prompt_version, commit=False)
            scored += 1
    store.commit()
    return {"scored": scored, "errors": errors, "pending": len(jobs) - scored, "error_samples": samples}
