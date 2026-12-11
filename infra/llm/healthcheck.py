#!/usr/bin/env python3
"""Check every local model server: is it up, how slow is it, how fast does it generate?

    python3 infra/llm/healthcheck.py                    # every (machine, model) in machines.toml
    python3 infra/llm/healthcheck.py --host pc-1        # one machine; --backend vllm: one kind of server
    python3 infra/llm/healthcheck.py --router           # also the router, as a member sees it
    python3 infra/llm/healthcheck.py --url http://research-2:8080/v1 --model some/model-id
    python3 infra/llm/healthcheck.py --json             # machine-readable

For each server: GET /v1/models, then one small completion. Prints the time to answer and
tokens per second. Run it twice: the first request after a restart includes loading the model
into memory. Exit status is 1 if anything is down (so it can page from cron or launchd).

Works the same for every backend (mlx, ollama, vllm, llamacpp): they all speak the OpenAI API.
vLLM and llama-server answer /v1/models only once the model is loaded, so a server that is
still loading shows as DOWN for the first minute or so after a start.

The model servers take no key. For --router the key comes from MTC_LLM_KEY in the environment.
Run this from a machine that can reach the model ports (the router machine, or a founder's laptop).
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inventory  # noqa: E402

PROMPT = "Count from 1 to 40, separated by spaces."


def http_json(url: str, body: dict | None, key: str, timeout: float) -> dict:
    headers = {"Content-Type": "application/json"}
    if key:
        headers["Authorization"] = f"Bearer {key}"
    req = urllib.request.Request(url, data=json.dumps(body).encode() if body is not None else None, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def check(api_base: str, model: str, key: str = "", timeout: float = 120.0, max_tokens: int = 96,
          fetch=http_json, clock=time.monotonic) -> dict:
    """{"ok", "models_ok", "latency_s", "completion_tokens", "tokens_per_sec", "error"}"""
    out = {"api_base": api_base, "model": model, "ok": False, "models_ok": False, "latency_s": None,
           "completion_tokens": None, "tokens_per_sec": None, "error": None}
    try:
        listed = fetch(api_base + "/models", None, key, min(timeout, 15))
        out["models_ok"] = isinstance(listed.get("data"), list)
    except Exception as e:
        out["error"] = f"/models: {type(e).__name__}: {e}"
        return out
    body = {"model": model, "messages": [{"role": "user", "content": PROMPT}], "temperature": 0,
            "max_tokens": max_tokens}
    t0 = clock()
    try:
        reply = fetch(api_base + "/chat/completions", body, key, timeout)
        text = reply["choices"][0]["message"]["content"]
    except Exception as e:
        out["error"] = f"completion: {type(e).__name__}: {e}"
        return out
    dt = max(clock() - t0, 1e-9)
    n = (reply.get("usage") or {}).get("completion_tokens")
    if not n:                                    # server reported no usage: rough count
        n = max(1, len(text.split()))
    out.update(ok=True, latency_s=dt, completion_tokens=int(n), tokens_per_sec=n / dt)
    return out


def label_for(s: dict) -> str:
    """"fast @ pc-2:8080 (vllm, GPU 0,1)" for one inventory.servers() entry."""
    place = s["backend"]
    if s.get("gpu_ids") is not None:
        place += ", GPU " + ",".join(str(i) for i in s["gpu_ids"])
    return f"{s['alias']} @ {s['host']}:{s['port']} ({place})"


def fmt(label: str, r: dict) -> str:
    if not r["ok"]:
        return f"DOWN  {label:<40} {r['error']}"
    return (f"ok    {label:<40} {r['latency_s']:6.1f} s  {r['completion_tokens']:4d} tokens  "
            f"{r['tokens_per_sec']:6.1f} tok/s")


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    ap.add_argument("-i", "--inventory", default=str(inventory.DEFAULT))
    ap.add_argument("--url", help="check one OpenAI-compatible base URL instead of the inventory")
    ap.add_argument("--model", default="default", help="model id to ask for with --url")
    ap.add_argument("--host", help="only this machine from the inventory")
    ap.add_argument("--backend", choices=sorted(inventory.BASE_PORT), help="only servers of this kind")
    ap.add_argument("--router", action="store_true", help="also check each alias through the router")
    ap.add_argument("--timeout", type=float, default=120.0)
    ap.add_argument("--max-tokens", type=int, default=96)
    ap.add_argument("--json", action="store_true")
    a = ap.parse_args(argv)
    key = os.environ.get("MTC_LLM_KEY", "")
    targets = []
    if a.url:
        targets.append((f"{a.model} @ {a.url}", a.url.rstrip("/"), a.model, key))
    else:
        try:
            inv = inventory.load(a.inventory)
            servers = inventory.servers(inv)
        except (OSError, ValueError, KeyError) as e:
            print(f"error: {e}", file=sys.stderr)
            return 2
        servers = [s for s in servers if (not a.host or s["host"] == a.host)
                   and (not a.backend or s["backend"] == a.backend)]
        if not servers:
            print("error: no server in the inventory matches --host/--backend", file=sys.stderr)
            return 2
        for s in servers:
            targets.append((label_for(s), s["api_base"], s["model"], ""))
        if a.router:
            r = inv["router"]
            base = f"http://{r.get('host', '127.0.0.1')}:{r.get('port', 4000)}/v1"
            for alias in sorted({s["alias"] for s in servers}):
                targets.append((f"{alias} via router", base, alias, key))
    results = []
    for label, base, model, k in targets:
        r = check(base, model, k, a.timeout, a.max_tokens)
        r["label"] = label
        results.append(r)
        if not a.json:
            print(fmt(label, r), flush=True)
    if a.json:
        print(json.dumps(results, indent=1))
    else:
        up = sum(r["ok"] for r in results)
        print(f"{up}/{len(results)} up")
    return 0 if results and all(r["ok"] for r in results) else 1


if __name__ == "__main__":
    sys.exit(main())
