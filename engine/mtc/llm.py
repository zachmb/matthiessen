"""Client for the firm's local model endpoint (OpenAI-compatible, served from the Mac minis).

Set MTC_LLM_URL (default http://127.0.0.1:4000/v1) and MTC_LLM_KEY (your personal key).
See infra/README.md for how the endpoint is set up.
"""
from __future__ import annotations

import json
import os
import urllib.request


def ask(prompt: str, model: str = "default", system: str | None = None, temperature: float = 0.2,
        max_tokens: int = 1024) -> str:
    url = os.environ.get("MTC_LLM_URL", "http://127.0.0.1:4000/v1").rstrip("/") + "/chat/completions"
    msgs = ([{"role": "system", "content": system}] if system else []) + [{"role": "user", "content": prompt}]
    body = json.dumps({"model": model, "messages": msgs, "temperature": temperature, "max_tokens": max_tokens}).encode()
    req = urllib.request.Request(url, data=body, headers={
        "Content-Type": "application/json",
        "Authorization": f"Bearer {os.environ.get('MTC_LLM_KEY', '')}"})
    with urllib.request.urlopen(req, timeout=600) as r:
        return json.loads(r.read())["choices"][0]["message"]["content"]
