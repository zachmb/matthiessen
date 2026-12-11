"""Alerts to Discord (set MTC_DISCORD_WEBHOOK on the production box). Always also printed."""
from __future__ import annotations

import json
import os
import sys
import urllib.request


class Alerter:
    def __init__(self, webhook: str | None = "env"):
        self.webhook = os.environ.get("MTC_DISCORD_WEBHOOK") if webhook == "env" else webhook

    def send(self, text: str) -> None:
        print(f"[alert] {text}", file=sys.stderr)
        if not self.webhook:
            return
        try:
            req = urllib.request.Request(
                self.webhook, data=json.dumps({"content": text[:1900]}).encode(),
                headers={"Content-Type": "application/json", "User-Agent": "mtc-engine"})
            urllib.request.urlopen(req, timeout=5).read()
        except Exception as e:  # alerts must never take trading down
            print(f"[alert] webhook failed: {e}", file=sys.stderr)
