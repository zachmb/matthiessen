"""Client for the firm's LOCAL model endpoints (OpenAI-compatible, served from the Mac minis).

Nothing here talks to a cloud API: the URLs point at the LiteLLM router or straight at a mini.

Environment:
  MTC_LLM_URLS     comma list of base URLs (round-robin, failover), e.g.
                   http://research-1:4000/v1,http://research-2:4000/v1
  MTC_LLM_URL      one base URL (used when MTC_LLM_URLS is unset; default http://127.0.0.1:4000/v1)
  MTC_LLM_KEY      your personal key from the router
  MTC_LLM_TIMEOUT  seconds per request (default 600: big local models are slow)
  MTC_LLM_RETRIES  extra passes over the endpoint list after the first fails (default 2)
  MTC_LLM_CACHE    directory for the response cache (default engine/state/llm-cache);
                   "off" disables it

    from mtc import llm
    llm.ask("Summarize: ...")                                   # -> str
    llm.ask_json("Score this headline", {"sentiment": float})   # -> dict, validated
    llm.stats()                                                 # calls, cache hits, tokens, ...

Calls at temperature 0 are cached on disk, keyed by (model, system, prompt, temperature,
max_tokens), so re-running research gives the same answers without re-asking the model.
See docs/LOCAL-AI.md and infra/llm/.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path

DEFAULT_URL = "http://127.0.0.1:4000/v1"
DEFAULT_CACHE = Path(__file__).resolve().parents[1] / "state" / "llm-cache"
JSON_NUDGE = ("\n\nReturn ONLY one JSON object. No prose before or after it, no markdown fences, "
              "no comments.")


class LLMError(RuntimeError):
    """The model endpoints could not produce a usable answer."""


def http_transport(url: str, headers: dict, body: dict, timeout: float) -> dict:
    """POST body as JSON, return the decoded JSON reply. Tests replace this with a fake."""
    req = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _env_urls() -> list[str]:
    raw = os.environ.get("MTC_LLM_URLS") or os.environ.get("MTC_LLM_URL") or DEFAULT_URL
    return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()] or [DEFAULT_URL]


def _env_cache():
    raw = os.environ.get("MTC_LLM_CACHE")
    if raw is None:
        return DEFAULT_CACHE
    return None if raw.strip().lower() in ("", "off", "0", "none", "false") else Path(raw)


def _retryable(e: Exception) -> bool:
    """4xx (bad request, bad key, unknown model) fails the same way everywhere: don't retry.
    Timeouts, refused connections, 408/429 and 5xx are worth another endpoint."""
    code = getattr(e, "code", None)
    return not (isinstance(code, int) and 400 <= code < 500 and code not in (408, 429))


class Client:
    """One or more OpenAI-compatible endpoints with round-robin, failover, retries, a
    temperature-0 disk cache and counters. Thread-safe."""

    def __init__(self, urls=None, key: str | None = None, timeout: float | None = None,
                 retries: int | None = None, backoff: float = 0.5, cache_dir="env",
                 transport=None, sleep=time.sleep):
        if isinstance(urls, str):
            urls = urls.split(",")
        self.urls = [u.strip().rstrip("/") for u in urls if u.strip()] if urls else _env_urls()
        self.key = os.environ.get("MTC_LLM_KEY", "") if key is None else key
        self.timeout = float(os.environ.get("MTC_LLM_TIMEOUT", 600)) if timeout is None else timeout
        self.retries = int(os.environ.get("MTC_LLM_RETRIES", 2)) if retries is None else retries
        self.backoff = backoff
        self.cache_dir = _env_cache() if cache_dir == "env" else (Path(cache_dir) if cache_dir else None)
        self.transport = transport or http_transport
        self._sleep = sleep
        self._lock = threading.Lock()
        self._next = 0
        self.reset_stats()

    # ---- counters ----
    def reset_stats(self) -> None:
        with self._lock:
            self._stats = {"calls": 0, "cache_hits": 0, "requests": 0, "errors": 0, "failovers": 0,
                           "retries": 0, "failed_calls": 0, "json_retries": 0, "json_failures": 0,
                           "prompt_tokens": 0, "completion_tokens": 0, "seconds": 0.0,
                           "by_endpoint": {u: {"ok": 0, "errors": 0} for u in self.urls}}

    def stats(self) -> dict:
        with self._lock:
            s = dict(self._stats)
            s["by_endpoint"] = {u: dict(v) for u, v in self._stats["by_endpoint"].items()}
        s["tokens_per_sec"] = s["completion_tokens"] / s["seconds"] if s["seconds"] > 0 else 0.0
        return s

    def _bump(self, key: str, n=1, endpoint: str | None = None) -> None:
        with self._lock:
            if endpoint is not None:
                self._stats["by_endpoint"].setdefault(endpoint, {"ok": 0, "errors": 0})[key] += n
            else:
                self._stats[key] += n

    # ---- cache ----
    def _cache_path(self, model, system, prompt, temperature, max_tokens):
        if self.cache_dir is None or temperature != 0:
            return None
        blob = json.dumps([model, system, prompt, float(temperature), max_tokens], ensure_ascii=False)
        return self.cache_dir / (hashlib.sha256(blob.encode()).hexdigest() + ".json")

    @staticmethod
    def _cache_read(path: Path):
        try:
            return json.loads(path.read_text())["response"]
        except (OSError, ValueError, KeyError):
            return None

    @staticmethod
    def _cache_write(path: Path, record: dict) -> None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(f".{os.getpid()}.{threading.get_ident()}.tmp")
            tmp.write_text(json.dumps(record, ensure_ascii=False))
            os.replace(tmp, path)
        except OSError:
            pass                              # a read-only disk must not break research

    # ---- calls ----
    def ask(self, prompt: str, model: str = "default", system: str | None = None,
            temperature: float = 0.2, max_tokens: int = 1024, cache: bool = True) -> str:
        self._bump("calls")
        path = self._cache_path(model, system, prompt, temperature, max_tokens) if cache else None
        if path is not None:
            hit = self._cache_read(path)
            if hit is not None:
                self._bump("cache_hits")
                return hit
        msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
        body = {"model": model, "messages": msgs, "temperature": temperature, "max_tokens": max_tokens}
        text = self._post(body)
        if path is not None:
            self._cache_write(path, {"model": model, "system": system, "prompt": prompt,
                                     "temperature": temperature, "max_tokens": max_tokens,
                                     "response": text, "created": time.time()})
        return text

    def _post(self, body: dict) -> str:
        headers = {"Content-Type": "application/json", "Authorization": f"Bearer {self.key}"}
        n = len(self.urls)
        with self._lock:
            start = self._next
            self._next = (self._next + 1) % n
        last = None
        for attempt in range(self.retries + 1):
            if attempt:
                self._bump("retries")
                self._sleep(self.backoff * 2 ** (attempt - 1))
            for k in range(n):
                base = self.urls[(start + k) % n]
                if k:
                    self._bump("failovers")
                self._bump("requests")
                t0 = time.monotonic()
                try:
                    reply = self.transport(base + "/chat/completions", headers, body, self.timeout)
                    text = reply["choices"][0]["message"]["content"]
                    if not isinstance(text, str):
                        raise ValueError("reply has no text content")
                except Exception as e:        # dead mini, timeout, bad reply: try the next one
                    last = e
                    self._bump("errors")
                    self._bump("errors", endpoint=base)
                    if not _retryable(e):
                        self._bump("failed_calls")
                        raise LLMError(f"{base}: {type(e).__name__}: {e}") from e
                    continue
                usage = reply.get("usage") or {}
                with self._lock:
                    self._stats["seconds"] += time.monotonic() - t0
                    self._stats["prompt_tokens"] += int(usage.get("prompt_tokens") or 0)
                    self._stats["completion_tokens"] += int(usage.get("completion_tokens") or 0)
                self._bump("ok", endpoint=base)
                return text
        self._bump("failed_calls")
        raise LLMError(f"all {n} endpoint(s) failed after {self.retries + 1} pass(es); "
                       f"last error: {type(last).__name__}: {last}") from last

    def ask_json(self, prompt: str, schema_hint=None, model: str = "default",
                 system: str | None = None, temperature: float = 0.0, max_tokens: int = 1024,
                 cache: bool = True) -> dict:
        """Ask for a JSON object and return it as a dict.

        schema_hint is either a string shown to the model (e.g. '{"sentiment": -1..1}') or a
        dict {key: type | (types) | None} that is both shown to the model and enforced: every
        key must be present with that type (None = any). The first {...} block in the reply is
        used, so chatter and code fences around it are tolerated. If the reply has no valid
        object, the model is asked once more with a "return only JSON" nudge; then LLMError."""
        full = prompt + _hint_text(schema_hint)
        problem = None
        for attempt in range(2):
            if attempt:
                self._bump("json_retries")
            p = full if not attempt else f"{full}{JSON_NUDGE}\n(Your last reply was rejected: {problem}.)"
            raw = self.ask(p, model=model, system=system, temperature=temperature,
                           max_tokens=max_tokens, cache=cache)
            obj = extract_json(raw)
            problem = "no JSON object found" if obj is None else validate_json(obj, schema_hint)
            if problem is None:
                return obj
        self._bump("json_failures")
        raise LLMError(f"model did not return valid JSON ({problem}); reply began: {str(raw)[:160]!r}")


# ---- JSON helpers ------------------------------------------------------------------------------

_THINK = re.compile(r"<think>.*?</think>", re.S | re.I)


def extract_json(text: str):
    """The first balanced {...} block in text that parses as a JSON object, or None.
    Reasoning-model <think> blocks are dropped first."""
    if not isinstance(text, str):
        return None
    text = _THINK.sub("", text)
    dec = json.JSONDecoder()
    i = text.find("{")
    while i != -1:
        try:
            obj, _ = dec.raw_decode(text, i)
            if isinstance(obj, dict):
                return obj
        except ValueError:
            pass
        i = text.find("{", i + 1)
    return None


def _type_name(t) -> str:
    if t is None:
        return "any"
    if isinstance(t, tuple):
        return " or ".join(_type_name(x) for x in t)
    return {str: "string", float: "number", int: "integer", bool: "boolean", list: "array",
            dict: "object"}.get(t, getattr(t, "__name__", str(t)))


def _hint_text(schema_hint) -> str:
    if not schema_hint:
        return "\n\nAnswer with one JSON object."
    if isinstance(schema_hint, dict):
        shape = "{" + ", ".join(f'"{k}": <{_type_name(t)}>' for k, t in schema_hint.items()) + "}"
    else:
        shape = str(schema_hint)
    return f"\n\nAnswer with one JSON object of this shape:\n{shape}"


def validate_json(obj, schema_hint) -> str | None:
    """None if obj fits the hint, else a short description of the problem."""
    if not isinstance(obj, dict):
        return "not a JSON object"
    if not isinstance(schema_hint, dict):
        return None
    for k, t in schema_hint.items():
        if k not in obj:
            return f"missing key {k!r}"
        if t is None:
            continue
        v, types = obj[k], (t if isinstance(t, tuple) else (t,))
        ok = any((isinstance(v, (int, float)) and not isinstance(v, bool)) if x is float
                 else (isinstance(v, int) and not isinstance(v, bool)) if x is int
                 else isinstance(v, x) for x in types)
        if not ok:
            return f"key {k!r} should be {_type_name(t)}"
    return None


# ---- module-level default client (configured from the environment) ------------------------------

_default: Client | None = None
_default_sig = None
_default_lock = threading.Lock()


def client() -> Client:
    """The shared client; rebuilt if the MTC_LLM_* environment changed."""
    global _default, _default_sig
    sig = tuple(os.environ.get(k) for k in ("MTC_LLM_URLS", "MTC_LLM_URL", "MTC_LLM_KEY",
                                            "MTC_LLM_TIMEOUT", "MTC_LLM_RETRIES", "MTC_LLM_CACHE"))
    with _default_lock:
        if _default is None or sig != _default_sig:
            _default, _default_sig = Client(), sig
        return _default


def ask(prompt: str, model: str = "default", system: str | None = None, temperature: float = 0.2,
        max_tokens: int = 1024) -> str:
    return client().ask(prompt, model=model, system=system, temperature=temperature, max_tokens=max_tokens)


def ask_json(prompt: str, schema_hint=None, model: str = "default", system: str | None = None,
             temperature: float = 0.0, max_tokens: int = 1024) -> dict:
    return client().ask_json(prompt, schema_hint, model=model, system=system,
                             temperature=temperature, max_tokens=max_tokens)


def stats() -> dict:
    return client().stats()


def reset_stats() -> None:
    client().reset_stats()
